#!/usr/bin/env python3
"""Verify that an .otio file faithfully matches its source Shotcut .mlt.

Usage:
    python verify_conversion.py input.mlt output.otio
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path

import opentimelineio as otio

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mltToOtio import parse_time, props_of, parse_markers  # noqa: E402


def plain(value):
    """Convert OTIO AnyDictionary/AnyVector metadata into plain Python."""
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [plain(v) for v in value]
    return value


class Verifier:
    def __init__(self, mlt_path: Path, otio_path: Path):
        self.mlt_path = Path(mlt_path).resolve()
        self.otio_path = Path(otio_path).resolve()
        self.otio_dir = self.otio_path.parent
        self.root = ET.parse(self.mlt_path).getroot()
        self.tl = otio.adapters.read_from_file(str(self.otio_path))
        self.profile = self.root.find("profile")
        self.fps_num = int(float(self.profile.attrib.get("frame_rate_num", 30)))
        self.fps_den = int(float(self.profile.attrib.get("frame_rate_den", 1)))
        self.fps = self.fps_num / self.fps_den
        self.errors = []
        self.checks = 0
        self.elements_by_id = {}
        for tag in ("chain", "producer", "playlist", "tractor"):
            for el in self.root.findall(tag):
                if "id" in el.attrib:
                    self.elements_by_id[el.attrib["id"]] = el

    def pt(self, v):
        return parse_time(v, self.fps_num, self.fps_den)

    def check(self, cond, msg):
        self.checks += 1
        if not cond:
            self.errors.append(msg)

    def eq(self, a, b, msg):
        self.check(a == b, f"{msg}: expected {b!r}, got {a!r}")

    # -- helpers mirroring the source XML --------------------------------
    def producer_length(self, el):
        p = props_of(el)
        if p.get("length", "").strip():
            return self.pt(p["length"])
        return self.pt(el.attrib.get("out", "0")) - self.pt(el.attrib.get("in", "0")) + 1

    def is_background(self, pid):
        el = self.elements_by_id.get(pid)
        if el is None:
            return False
        if el.tag == "producer":
            p = props_of(el)
            if p.get("mlt_service") in ("color", "colour") and p.get("resource") in ("0", "black"):
                return True
        if el.tag == "playlist":
            ch = [c for c in el if c.tag in ("entry", "blank")]
            if len(ch) == 1 and ch[0].tag == "entry":
                ce = self.elements_by_id.get(ch[0].attrib.get("producer", ""))
                if ce is not None and ce.tag == "producer":
                    cp = props_of(ce)
                    if cp.get("mlt_service") in ("color", "colour") and cp.get("resource") in ("0", "black"):
                        return True
        return False

    def entry_range(self, el, entry):
        in_raw = entry.attrib.get("in")
        if in_raw is None:
            in_raw = el.attrib.get("in", "0")
        in_f = self.pt(in_raw)
        out_raw = entry.attrib.get("out")
        out_f = self.pt(out_raw) if out_raw is not None else self.pt(el.attrib.get("out", "0"))
        return in_f, out_f, out_f - in_f + 1

    def resource_abs(self, el):
        p = props_of(el)
        raw = p.get("resource", el.attrib.get("resource", ""))
        if (p.get("mlt_service") == "timewarp" or "warp_resource" in p) and p.get("warp_resource"):
            raw = p["warp_resource"]
        raw = raw.strip()
        if raw.startswith("file://"):
            from urllib.parse import unquote, urlparse
            return os.path.normpath(unquote(urlparse(raw).path))
        if os.path.isabs(raw):
            return os.path.normpath(raw)
        return os.path.normpath(os.path.join(str(self.mlt_path.parent), raw))

    def verify_effect(self, fx, fe, label):
        fp = props_of(fx)
        service = fp.get("mlt_service", "")
        shotcut_filter = fp.get("shotcut:filter", "")
        disable = fx.attrib.get("disable", fp.get("disable", "0"))
        enabled = str(disable).strip().lower() not in ("1", "true", "yes")
        self.eq(fe.effect_name, service, f"{label} effect_name")
        self.eq(fe.name, shotcut_filter or service or fx.attrib.get("id", "effect"), f"{label} name")
        self.eq(bool(fe.enabled), enabled, f"{label} enabled")
        em = plain(fe.metadata.get("mlt", {}))
        self.eq(em.get("filter_id"), fx.attrib.get("id"), f"{label} filter id")
        self.eq(em.get("attributes"), dict(fx.attrib), f"{label} attributes")
        self.eq(em.get("properties"), fp, f"{label} properties")
        in_raw = fx.attrib.get("in")
        out_raw = fx.attrib.get("out")
        self.eq(em.get("in_frame"), self.pt(in_raw) if in_raw is not None else None, f"{label} in frame")
        self.eq(em.get("out_frame"), self.pt(out_raw) if out_raw is not None else None, f"{label} out frame")
        self.eq(em.get("in"), in_raw, f"{label} raw in")
        self.eq(em.get("out"), out_raw, f"{label} raw out")
        self.eq(em.get("service"), service, f"{label} service")
        self.eq(em.get("shotcut_filter"), shotcut_filter, f"{label} shotcut filter")

    # -- checks ------------------------------------------------------------
    def verify(self):
        root = self.root
        tl = self.tl
        mlt_meta = plain(tl.metadata.get("mlt", {}))
        tractor = root.findall("tractor")[-1]
        tractor_props = props_of(tractor)
        expected_duration = self.pt(tractor.attrib.get("out", "0")) - self.pt(tractor.attrib.get("in", "0")) + 1

        # timeline basics
        self.eq(tl.name, self.mlt_path.stem, "timeline name")
        self.eq(int(round(tl.duration().value)), expected_duration, "timeline duration frames")
        self.eq(tl.duration().rate, self.fps, "timeline frame rate")
        self.eq(mlt_meta.get("profile"), dict(self.profile.attrib), "profile attributes")
        self.eq(mlt_meta.get("root_attributes"), dict(root.attrib), "root attributes")
        self.eq(mlt_meta.get("tractor", {}).get("id"), tractor.attrib.get("id"), "tractor id")
        self.eq(mlt_meta.get("tractor", {}).get("attributes"), dict(tractor.attrib), "tractor attributes")
        self.eq(mlt_meta.get("tractor", {}).get("properties"), tractor_props, "tractor properties")
        self.eq(mlt_meta.get("tractor", {}).get("duration_frames"), expected_duration, "tractor duration frames")
        self.check(not mlt_meta.get("timeline_duration_warning"), "no timeline duration warning")
        self.check(tl.global_start_time is None or tl.global_start_time.value == 0, "global start time is zero")

        # transitions
        xml_trans = tractor.findall("transition")
        otio_trans = mlt_meta.get("transitions", [])
        self.eq(len(otio_trans), len(xml_trans), "transition count")
        for i, (x, o) in enumerate(zip(xml_trans, otio_trans)):
            self.eq(o.get("id"), x.attrib.get("id"), f"transition[{i}] id")
            self.eq(o.get("attributes"), dict(x.attrib), f"transition[{i}] attributes")
            self.eq(o.get("properties"), props_of(x), f"transition[{i}] properties")

        # producers / chains: all attributes, properties and filters preserved
        xml_producers = {}
        for tag in ("chain", "producer"):
            for el in root.findall(tag):
                if "id" in el.attrib:
                    xml_producers[el.attrib["id"]] = el
        otio_producers = mlt_meta.get("producers", {})
        self.eq(set(otio_producers.keys()), set(xml_producers.keys()), "producer id set")
        for pid, el in xml_producers.items():
            om = otio_producers.get(pid, {})
            self.eq(om.get("attributes"), dict(el.attrib), f"producer {pid} attributes")
            self.eq(om.get("properties"), props_of(el), f"producer {pid} properties")
            xf = el.findall("filter")
            of = om.get("filters", [])
            self.eq(len(of), len(xf), f"producer {pid} filter count")
            for j, (fx, fo) in enumerate(zip(xf, of)):
                self.eq(fo.get("attributes"), dict(fx.attrib), f"producer {pid} filter[{j}] attributes")
                self.eq(fo.get("properties"), props_of(fx), f"producer {pid} filter[{j}] properties")

        # bin playlists
        track_pids = {t.attrib.get("producer") for t in tractor.findall("track")}
        xml_bin = {pid: pl for pid, pl in ((e.attrib.get("id"), e) for e in root.findall("playlist"))
                   if pid not in track_pids and pid != "background"}
        otio_bin = mlt_meta.get("bin", {})
        self.eq(set(otio_bin.keys()), set(xml_bin.keys()), "bin playlist id set")
        for pid, pl in xml_bin.items():
            ob = otio_bin.get(pid, {})
            self.eq(ob.get("attributes"), dict(pl.attrib), f"bin {pid} attributes")
            self.eq(ob.get("properties"), props_of(pl), f"bin {pid} properties")
            self.eq(ob.get("entries"), [dict(c.attrib) for c in pl if c.tag in ("entry", "blank")],
                     f"bin {pid} entries")

        # markers
        xml_markers = parse_markers(tractor, self.fps_num, self.fps_den)
        otio_markers = list(tl.tracks.markers)
        self.eq(len(otio_markers), len(xml_markers), "marker count")
        for i, (xm, om) in enumerate(zip(xml_markers, otio_markers)):
            self.eq(om.name, xm["name"], f"marker[{i}] name")
            self.eq(int(round(om.marked_range.start_time.value)), xm["start_frame"], f"marker[{i}] start frame")
            self.eq(int(round(om.marked_range.duration.value)), xm["duration_frames"], f"marker[{i}] duration frames")
            self.eq(om.color, xm["color"], f"marker[{i}] color")
            self.eq(plain(om.metadata.get("mlt", {})).get("start"), xm["raw"].get("start"), f"marker[{i}] raw start")
            self.eq(plain(om.metadata.get("mlt", {})).get("end"), xm["raw"].get("end"), f"marker[{i}] raw end")

        # tractor track order (excluding background)
        expected_track_refs = []
        for idx, tref in enumerate(tractor.findall("track")):
            pid = tref.attrib.get("producer", "")
            if self.is_background(pid):
                continue
            expected_track_refs.append((idx, pid, dict(tref.attrib)))
        self.eq(len(tl.tracks), len(expected_track_refs), "OTIO track count")

        checked_paths = []
        for ti, (tref_idx, pid, tref_attrs) in enumerate(expected_track_refs):
            if ti >= len(tl.tracks):
                break
            otio_track = tl.tracks[ti]
            el = self.elements_by_id.get(pid)
            self.check(el is not None, f"track[{ti}] playlist {pid} exists")
            if el is None:
                continue
            pl_props = props_of(el)
            hide = tref_attrs.get("hide", "")
            expected_kind = "Audio" if hide == "video" else "Video"
            self.eq(str(otio_track.kind), expected_kind, f"track[{ti}] kind")
            expected_name = pl_props.get("shotcut:name") or el.attrib.get("id")
            self.eq(otio_track.name, expected_name, f"track[{ti}] name")
            tm = plain(otio_track.metadata.get("mlt", {}))
            self.eq(tm.get("playlist"), pid, f"track[{ti}] playlist id")
            self.eq(tm.get("track_ref"), tref_attrs, f"track[{ti}] track ref attrs")
            self.eq(tm.get("track_index"), tref_idx, f"track[{ti}] tractor track index")
            self.eq(tm.get("hide"), hide, f"track[{ti}] hide")
            self.eq(tm.get("properties"), pl_props, f"track[{ti}] playlist properties")
            self.eq(int(round(otio_track.duration().value)), expected_duration, f"track[{ti}] duration frames")

            # playlist filters -> track effects
            pl_filters = el.findall("filter")
            self.eq(len(otio_track.effects), len(pl_filters), f"track[{ti}] effect count")
            for fi, (fx, fe) in enumerate(zip(pl_filters, otio_track.effects)):
                self.verify_effect(fx, fe, f"track[{ti}] effect[{fi}]")

            # track children: blanks + entries, plus optional trailing implicit gap
            xml_children = [c for c in el if c.tag in ("blank", "entry")]
            otio_children = list(otio_track)
            implicit_tail = False
            if len(otio_children) == len(xml_children) + 1:
                last = otio_children[-1]
                if isinstance(last, otio.schema.Gap) and plain(last.metadata.get("mlt", {})).get("implicit_trailing_blank"):
                    implicit_tail = True
                    otio_children = otio_children[:-1]
            elif len(otio_children) == len(xml_children):
                pass
            self.eq(len(otio_children), len(xml_children), f"track[{ti}] child count")
            running = 0
            for ci, (xc, oc) in enumerate(zip(xml_children, otio_children)):
                if xc.tag == "blank":
                    exp_len = self.pt(xc.attrib.get("length", "0"))
                    self.check(isinstance(oc, otio.schema.Gap), f"track[{ti}] child[{ci}] is Gap")
                    if isinstance(oc, otio.schema.Gap):
                        self.eq(int(round(oc.source_range.duration.value)), exp_len, f"track[{ti}] child[{ci}] gap frames")
                        self.eq(plain(oc.metadata.get("mlt", {})).get("length"), xc.attrib.get("length"), f"track[{ti}] child[{ci}] raw blank length")
                    running += exp_len
                else:
                    ep = xc.attrib.get("producer", "")
                    pel = self.elements_by_id.get(ep)
                    self.check(isinstance(oc, otio.schema.Clip), f"track[{ti}] child[{ci}] is Clip")
                    if pel is None or not isinstance(oc, otio.schema.Clip):
                        continue
                    in_f, out_f, dur_f = self.entry_range(pel, xc)
                    self.eq(int(round(oc.source_range.start_time.value)), in_f, f"track[{ti}] child[{ci}] source in frame")
                    self.eq(int(round(oc.source_range.duration.value)), dur_f, f"track[{ti}] child[{ci}] source duration frames")
                    self.eq(int(round(oc.source_range.start_time.rate)), self.fps, f"track[{ti}] child[{ci}] source rate")
                    cm = plain(oc.metadata.get("mlt", {}))
                    self.eq(cm.get("producer"), ep, f"track[{ti}] child[{ci}] producer id")
                    self.eq(cm.get("producer_attributes"), dict(pel.attrib), f"track[{ti}] child[{ci}] producer attrs")
                    self.eq(cm.get("producer_properties"), props_of(pel), f"track[{ti}] child[{ci}] producer properties")
                    ce = cm.get("entry", {})
                    self.eq(ce.get("in"), xc.attrib.get("in"), f"track[{ti}] child[{ci}] entry in raw")
                    self.eq(ce.get("out"), xc.attrib.get("out"), f"track[{ti}] child[{ci}] entry out raw")
                    self.eq(ce.get("in_frame"), in_f, f"track[{ti}] child[{ci}] entry in frame")
                    self.eq(ce.get("out_frame"), out_f, f"track[{ti}] child[{ci}] entry out frame")

                    # media reference
                    ref = oc.media_reference
                    self.check(isinstance(ref, otio.schema.ExternalReference),
                               f"track[{ti}] child[{ci}] ExternalReference")
                    if isinstance(ref, otio.schema.ExternalReference):
                        url = ref.target_url
                        self.check(not os.path.isabs(url), f"track[{ti}] child[{ci}] relative target_url: {url!r}")
                        resolved = os.path.normpath(os.path.join(str(self.otio_dir), url))
                        expected_abs = self.resource_abs(pel)
                        self.eq(resolved, expected_abs, f"track[{ti}] child[{ci}] resolved path")
                        self.check(os.path.isfile(resolved), f"track[{ti}] child[{ci}] source exists: {resolved}")
                        checked_paths.append((url, resolved))
                        self.eq(plain(ref.metadata.get("mlt", {})).get("resource_absolute"), expected_abs,
                                f"track[{ti}] child[{ci}] media metadata absolute")
                        self.check(not plain(ref.metadata.get("mlt", {})).get("missing", True),
                                   f"track[{ti}] child[{ci}] media not missing")
                        exp_len = self.producer_length(pel)
                        if ref.available_range is not None:
                            self.eq(int(round(ref.available_range.start_time.value)), 0,
                                    f"track[{ti}] child[{ci}] available range start")
                            self.eq(int(round(ref.available_range.duration.value)), exp_len,
                                    f"track[{ti}] child[{ci}] available range duration")

                    # producer filters -> clip effects
                    xfilters = pel.findall("filter")
                    self.eq(len(oc.effects), len(xfilters), f"track[{ti}] child[{ci}] effect count")
                    for fi, (fx, fe) in enumerate(zip(xfilters, oc.effects)):
                        self.verify_effect(fx, fe, f"track[{ti}] child[{ci}] effect[{fi}]")
                    running += dur_f

            if implicit_tail:
                tail = otio_track[-1]
                self.eq(int(round(tail.source_range.duration.value)), expected_duration - running,
                        f"track[{ti}] trailing gap frames")
                self.eq(tm.get("content_duration_frames"), running, f"track[{ti}] content duration frames")
            else:
                self.eq(running, expected_duration, f"track[{ti}] raw total frames")

        # check every external reference anywhere in the timeline is relative & resolves
        all_clips = 0
        for track in tl.tracks:
            for child in track:
                if isinstance(child, otio.schema.Clip):
                    all_clips += 1
                    if isinstance(child.media_reference, otio.schema.ExternalReference):
                        url = child.media_reference.target_url
                        self.check(not os.path.isabs(url), f"clip {child.name!r} target_url relative")
                        self.check(os.path.isfile(os.path.join(str(self.otio_dir), url)),
                                   f"clip {child.name!r} target exists relative to .otio")
        self.check(all_clips > 0, "at least one clip present")

        return self.errors, self.checks, checked_paths


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2:
        mlt_path, otio_path = Path(argv[0]), Path(argv[1])
    elif len(argv) == 0:
        script_dir = Path(__file__).resolve().parent
        mlt_path = script_dir.parent / "horizontal" / "horizontal.mlt"
        otio_path = script_dir / "export" / "horizontal.otio"
    else:
        print("Usage: verify_conversion.py [input.mlt output.otio]", file=sys.stderr)
        return 2

    v = Verifier(mlt_path, otio_path)
    errors, checks, paths = v.verify()
    print(f"MLT : {mlt_path}")
    print(f"OTIO: {otio_path}")
    print(f"Checks run: {checks}")
    print(f"Unique media references checked: {len(set(paths))}")
    for url, resolved in sorted(set(paths)):
        print(f"  {url} -> {resolved} [{'OK' if os.path.isfile(resolved) else 'MISSING'}]")
    if errors:
        print(f"FAILED: {len(errors)} problem(s)")
        for e in errors:
            print("  - " + e)
        return 1
    print("PASS: all MLT properties matched in OTIO")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
