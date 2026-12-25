#!/usr/bin/env python3
"""Convert a Shotcut / MLT (.mlt) project into an OpenTimelineIO (.otio) file.

Usage:
    python mltToOtio.py path/to/project.mlt
    python mltToOtio.py path/to/project.mlt -o path/to/output_dir

By default the .otio file is written next to this script
(mltToOtio/<project>.otio).  Use `-o mltToOtio/export` to write it into the
export subfolder.  Media reference paths in the .otio are stored relative to
the directory containing the .otio file.

The converter is read-only with respect to the input .mlt project.
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import sys
import xml.etree.ElementTree as ET
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    import opentimelineio as otio
except ImportError as exc:  # pragma: no cover
    sys.stderr.write(
        "OpenTimelineIO is not installed in this Python environment.\n"
        "Use the local venv: mltToOtio/build/venv/bin/python mltToOtio.py <file.mlt>\n"
        "or install locally: python -m pip install opentimelineio\n"
    )
    raise SystemExit(2) from exc


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_EXPORT_DIR = SCRIPT_DIR / "export"


# ---------------------------------------------------------------------------
# MLT helpers
# ---------------------------------------------------------------------------

def props_of(elem: ET.Element) -> dict:
    """Return direct <property name="..."> children as an ordered dict."""
    out = {}
    if elem is None:
        return out
    for p in elem.findall("property"):
        out[p.attrib.get("name", "")] = p.text if p.text is not None else ""
    return out


def parse_time(value, fps_num: int, fps_den: int) -> int:
    """Convert an MLT time value (clock string or frame count) to frames."""
    if value is None:
        return 0
    s = str(value).strip()
    if not s:
        return 0
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    neg = s.startswith("-")
    if neg:
        s = s[1:]
    # MLT clock format: HH:MM:SS.mmm (may omit hours: MM:SS.mmm)
    parts = s.split(":")
    try:
        if len(parts) == 3:
            h, m, sec = int(parts[0]), int(parts[1]), Decimal(parts[2])
        elif len(parts) == 2:
            h, m, sec = 0, int(parts[0]), Decimal(parts[1])
        else:
            sec = Decimal(s)
            h = 0
            m = 0
    except Exception as exc:
        raise ValueError(f"Unrecognised MLT time value: {value!r}") from exc
    total_seconds = Decimal(h * 3600 + m * 60) + sec
    frames = total_seconds * Decimal(fps_num) / Decimal(fps_den)
    frames_int = int(frames.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -frames_int if neg else frames_int


def get_fps(root: ET.Element):
    prof = root.find("profile")
    if prof is None:
        return 30, 1, 30.0
    num = int(float(prof.attrib.get("frame_rate_num", "30")))
    den = int(float(prof.attrib.get("frame_rate_den", "1")))
    if den == 0:
        den = 1
    return num, den, num / den


def rt(frames: int, fps: float) -> otio.opentime.RationalTime:
    return otio.opentime.RationalTime(int(frames), fps)


def trange(start: int, duration: int, fps: float) -> otio.opentime.TimeRange:
    return otio.opentime.TimeRange(
        start_time=rt(start, fps),
        duration=rt(duration, fps),
    )


def safe_json(value):
    """Make sure a metadata value is JSON serialisable."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): safe_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_json(v) for v in value]
    return str(value)


def find_filter_list(owner: ET.Element):
    """Return all filters attached directly to an MLT element."""
    return owner.findall("filter") if owner is not None else []


# ---------------------------------------------------------------------------
# Marker parsing
# ---------------------------------------------------------------------------

def parse_markers(tractor: ET.Element, fps_num: int, fps_den: int):
    markers = []
    if tractor is None:
        return markers
    for props_el in tractor.findall("properties"):
        if props_el.attrib.get("name") != "shotcut:markers":
            continue
        # Shotcut stores markers as <properties name="0"> children.
        marker_nodes = props_el.findall("properties")
        if not marker_nodes:
            # Very old format may store a JSON-like blob in a property.
            continue
        for idx, node in enumerate(marker_nodes):
            mp = props_of(node)
            if not mp:
                continue
            start_raw = mp.get("start")
            end_raw = mp.get("end")
            start_f = parse_time(start_raw, fps_num, fps_den)
            end_f = parse_time(end_raw, fps_num, fps_den) if end_raw not in (None, "") else start_f
            # Shotcut marker end is an inclusive frame position.
            dur_f = max(1, end_f - start_f + 1)
            text = mp.get("text", "") or ""
            color = mp.get("color", "") or None
            markers.append({
                "name": text,
                "start_frame": start_f,
                "end_frame": end_f,
                "duration_frames": dur_f,
                "color": color,
                "raw": mp,
                "index": node.attrib.get("name", str(idx)),
            })
    return markers


# ---------------------------------------------------------------------------
# Converter
# ---------------------------------------------------------------------------

class MltToOtioConverter:
    def __init__(self, mlt_path: Path, otio_path: Path):
        self.mlt_path = Path(mlt_path).resolve()
        self.mlt_dir = self.mlt_path.parent
        self.otio_path = Path(otio_path).resolve()
        self.otio_dir = self.otio_path.parent
        self.tree = ET.parse(self.mlt_path)
        self.root = self.tree.getroot()
        self.profile = self.root.find("profile")
        self.fps_num, self.fps_den, self.fps = get_fps(self.root)

        self.elements_by_id: dict[str, ET.Element] = {}
        for tag in ("chain", "producer", "playlist", "tractor"):
            for el in self.root.findall(tag):
                eid = el.attrib.get("id")
                if eid:
                    self.elements_by_id[eid] = el

        self.chains = {el.attrib["id"]: el for el in self.root.findall("chain") if "id" in el.attrib}
        self.producers = {el.attrib["id"]: el for el in self.root.findall("producer") if "id" in el.attrib}
        self.playlists = {el.attrib["id"]: el for el in self.root.findall("playlist") if "id" in el.attrib}
        self.tractors = {el.attrib["id"]: el for el in self.root.findall("tractor") if "id" in el.attrib}

    # -- time helpers -------------------------------------------------------
    def pt(self, value) -> int:
        return parse_time(value, self.fps_num, self.fps_den)

    # -- resource handling --------------------------------------------------
    def producer_length(self, el: ET.Element) -> int:
        props = props_of(el)
        if "length" in props and props["length"].strip():
            return self.pt(props["length"])
        out_v = el.attrib.get("out")
        in_v = el.attrib.get("in", "0")
        if out_v is not None:
            return self.pt(out_v) - self.pt(in_v) + 1
        return 0

    def resource_source(self, el: ET.Element) -> str | None:
        props = props_of(el)
        raw = props.get("resource", el.attrib.get("resource"))
        if raw is None:
            return None
        raw = raw.strip()
        if raw == "":
            return None
        service = props.get("mlt_service", "")
        # MLT timewarp producers keep the real path in warp_resource.
        if (service == "timewarp" or "warp_resource" in props) and props.get("warp_resource"):
            raw = props["warp_resource"].strip()
        if raw.startswith("file://"):
            parsed = urlparse(raw)
            return unquote(parsed.path)
        return raw

    def is_generator(self, el: ET.Element) -> bool:
        props = props_of(el)
        service = props.get("mlt_service", "")
        raw = (props.get("resource") or "").strip()
        if service in ("color", "colour", "noise", "tone", "count", "blipflash"):
            return True
        if raw in ("0", "black", "colour:black", "color:black"):
            return not self.resource_exists(raw)
        return False

    def resource_exists(self, raw: str) -> bool:
        if not raw:
            return False
        if raw.startswith("file://"):
            return os.path.isfile(unquote(urlparse(raw).path))
        p = raw if os.path.isabs(raw) else os.path.join(self.mlt_dir, raw)
        return os.path.isfile(p)

    def resource_abs(self, raw: str) -> str:
        if raw.startswith("file://"):
            return os.path.normpath(unquote(urlparse(raw).path))
        if os.path.isabs(raw):
            return os.path.normpath(raw)
        return os.path.normpath(os.path.join(self.mlt_dir, raw))

    def relative_url(self, abs_path: str) -> str:
        rel = os.path.relpath(abs_path, start=str(self.otio_dir))
        return rel.replace(os.sep, "/")

    def make_media_reference(self, el: ET.Element, producer_id: str):
        props = props_of(el)
        raw = self.resource_source(el) or ""
        length = self.producer_length(el)
        avail = trange(0, length, self.fps) if length > 0 else None
        service = props.get("mlt_service", "")
        if self.is_generator(el):
            gen_kind = "color" if service in ("color", "colour") or raw.startswith(("color:", "colour:")) else (service or "generator")
            params = {}
            for k, v in props.items():
                if k.startswith("meta."):
                    continue
                params[k] = v
            ref = otio.schema.GeneratorReference(
                name=f"{producer_id} ({gen_kind})",
                generator_kind=gen_kind,
                parameters=safe_json(params),
                available_range=avail,
                metadata={"mlt": safe_json({"producer": producer_id, "resource": raw, "mlt_service": service})},
            )
            return ref

        abs_path = self.resource_abs(raw) if raw else ""
        rel_url = self.relative_url(abs_path) if abs_path else raw
        ref = otio.schema.ExternalReference(
            target_url=rel_url,
            available_range=avail,
            metadata={"mlt": safe_json({
                "producer": producer_id,
                "resource_original": raw,
                "resource_absolute": abs_path,
                "mlt_service": service,
                "target_url_relative_to": str(self.otio_dir),
                "missing": bool(abs_path and not os.path.isfile(abs_path)),
            })},
        )
        return ref

    # -- filters -> OTIO effects -------------------------------------------
    def make_effect(self, filt: ET.Element):
        fprops = props_of(filt)
        service = fprops.get("mlt_service", "")
        shotcut_filter = fprops.get("shotcut:filter", "")
        disable_val = filt.attrib.get("disable", fprops.get("disable", "0"))
        enabled = str(disable_val).strip().lower() not in ("1", "true", "yes")
        in_raw = filt.attrib.get("in")
        out_raw = filt.attrib.get("out")
        in_f = self.pt(in_raw) if in_raw is not None else None
        out_f = self.pt(out_raw) if out_raw is not None else None
        meta = {
            "mlt": safe_json({
                "filter_id": filt.attrib.get("id"),
                "attributes": dict(filt.attrib),
                "properties": fprops,
                "in": in_raw,
                "out": out_raw,
                "in_frame": in_f,
                "out_frame": out_f,
                "service": service,
                "shotcut_filter": shotcut_filter,
                "disable": disable_val,
            })
        }
        return otio.schema.Effect(
            name=shotcut_filter or service or filt.attrib.get("id", "effect"),
            effect_name=service or shotcut_filter or "unknown",
            enabled=enabled,
            metadata=meta,
        )

    def effects_for(self, owner: ET.Element):
        return [self.make_effect(f) for f in find_filter_list(owner)]

    # -- producer / chain -> OTIO Clip -------------------------------------
    def entry_range(self, producer_el: ET.Element, entry: ET.Element):
        in_raw = entry.attrib.get("in")
        out_raw = entry.attrib.get("out")
        if in_raw is None:
            in_raw = producer_el.attrib.get("in", "0")
        in_f = self.pt(in_raw)
        if out_raw is not None:
            out_f = self.pt(out_raw)
        else:
            out_attr = producer_el.attrib.get("out")
            if out_attr is not None:
                out_f = self.pt(out_attr)
            else:
                out_f = self.producer_length(producer_el) - 1
        dur_f = max(0, out_f - in_f + 1)
        return in_raw, out_raw if out_raw is not None else out_attr, in_f, out_f, dur_f

    def make_clip(self, producer_id: str, entry: ET.Element):
        el = self.elements_by_id[producer_id]
        pprops = props_of(el)
        in_raw, out_raw, in_f, out_f, dur_f = self.entry_range(el, entry)
        caption = pprops.get("shotcut:caption")
        raw_res = self.resource_source(el)
        if caption:
            name = caption
        elif raw_res:
            name = os.path.basename(raw_res)
        elif pprops.get("mlt_service") == "color" or raw_res in ("0", "black"):
            name = producer_id
        else:
            name = producer_id

        ref = self.make_media_reference(el, producer_id)
        clip = otio.schema.Clip(
            name=name,
            media_reference=ref,
            source_range=trange(in_f, dur_f, self.fps),
            metadata={
                "mlt": safe_json({
                    "producer": producer_id,
                    "producer_type": el.tag,
                    "entry": {
                        "producer": entry.attrib.get("producer"),
                        "in": in_raw,
                        "out": out_raw,
                        "in_frame": in_f,
                        "out_frame": out_f,
                        "duration_frames": dur_f,
                    },
                    "producer_attributes": dict(el.attrib),
                    "producer_properties": pprops,
                })
            },
        )
        for eff in self.effects_for(el):
            clip.effects.append(eff)
        return clip

    # -- generic producer entry --------------------------------------------
    def make_item(self, producer_id: str, entry: ET.Element, stack_guard=None):
        el = self.elements_by_id.get(producer_id)
        if el is None:
            # Degenerate reference - keep it as a gap-like clip placeholder.
            return otio.schema.Gap(
                source_range=trange(0, 0, self.fps),
                metadata={"mlt": safe_json({"missing_producer": producer_id, "entry": dict(entry.attrib)})},
            )
        if el.tag in ("chain", "producer"):
            return self.make_clip(producer_id, entry)
        if el.tag == "tractor":
            return self.make_nested_stack(
                el, entry, kind="tractor", guard=stack_guard, name_hint=producer_id
            )
        if el.tag == "playlist":
            return self.make_nested_stack(
                el, entry, kind="playlist", guard=stack_guard, name_hint=producer_id
            )
        raise ValueError(f"Unsupported producer element type: {el.tag} ({producer_id})")

    def make_nested_stack(self, el: ET.Element, entry: ET.Element, kind: str, guard=None, name_hint=""):
        """Represent a nested tractor/playlist entry as an OTIO Stack."""
        guard = set() if guard is None else set(guard)
        key = (kind, el.attrib.get("id", id(el)))
        if key in guard:
            return otio.schema.Gap(
                source_range=trange(0, 0, self.fps),
                metadata={"mlt": safe_json({"recursive_reference": el.attrib.get("id")})},
            )
        guard.add(key)
        stack = otio.schema.Stack(
            name=props_of(el).get("shotcut:name") or el.attrib.get("id", name_hint),
            metadata={"mlt": safe_json({
                "nested": kind,
                "id": el.attrib.get("id"),
                "attributes": dict(el.attrib),
                "properties": props_of(el),
            })},
        )
        if kind == "tractor":
            self._populate_tracks_from_tractor(stack, el, guard)
        else:  # playlist used as nested composition
            track = self._build_track_from_playlist(el, guard, tractor_track_attr=None, index=0)
            stack.append(track)

        for eff in self.effects_for(el):
            stack.effects.append(eff)

        in_raw, out_raw, in_f, out_f, dur_f = self.entry_range(el, entry)
        if dur_f > 0:
            stack.source_range = trange(in_f, dur_f, self.fps)
        stack.metadata["mlt"]["entry"] = safe_json({
            "producer": entry.attrib.get("producer"),
            "in": in_raw,
            "out": out_raw,
            "in_frame": in_f,
            "out_frame": out_f,
            "duration_frames": dur_f,
        })
        return stack

    # -- playlist -> OTIO Track --------------------------------------------
    def is_background_track(self, producer_id: str) -> bool:
        el = self.elements_by_id.get(producer_id)
        if el is None:
            return False
        if el.tag == "producer":
            props = props_of(el)
            if props.get("mlt_service") in ("color", "colour") and (props.get("resource") in ("0", "black")):
                return True
        if el.tag == "playlist":
            entries = [c for c in el if c.tag in ("entry", "blank")]
            if len(entries) == 1 and entries[0].tag == "entry":
                child = self.elements_by_id.get(entries[0].attrib.get("producer", ""))
                if child is not None and child.tag == "producer":
                    cp = props_of(child)
                    if cp.get("mlt_service") in ("color", "colour") and cp.get("resource") in ("0", "black"):
                        return True
        return False

    def _build_track_from_playlist(self, pl: ET.Element, guard, tractor_track_attr, index: int,
                                   target_duration: int | None = None):
        pl_id = pl.attrib.get("id", f"playlist{index}")
        pl_props = props_of(pl)
        track_attrs = dict(tractor_track_attr) if tractor_track_attr is not None else {}
        hide = track_attrs.get("hide", "")
        if hide == "video" or pl_props.get("shotcut:audio") == "1":
            kind = otio.schema.TrackKind.Audio
        else:
            kind = otio.schema.TrackKind.Video
        name = pl_props.get("shotcut:name") or pl_id
        track = otio.schema.Track(
            name=name,
            kind=kind,
            metadata={"mlt": safe_json({
                "playlist": pl_id,
                "track_ref": track_attrs,
                "track_index": index,
                "hide": hide,
                "properties": pl_props,
            })},
        )
        for eff in self.effects_for(pl):
            track.effects.append(eff)

        total = 0
        for child in pl:
            if child.tag == "blank":
                len_f = self.pt(child.attrib.get("length", "0"))
                if len_f <= 0:
                    continue
                gap = otio.schema.Gap(
                    source_range=trange(0, len_f, self.fps),
                    metadata={"mlt": safe_json({
                        "blank": True,
                        "length": child.attrib.get("length"),
                        "length_frames": len_f,
                    })},
                )
                track.append(gap)
                total += len_f
            elif child.tag == "entry":
                pid = child.attrib.get("producer", "")
                producer_el = self.elements_by_id.get(pid)
                if producer_el is None:
                    continue
                if producer_el.tag in ("chain", "producer"):
                    _, _, _, _, dur_f = self.entry_range(producer_el, child)
                    track.append(self.make_clip(pid, child))
                else:
                    item = self.make_item(pid, child, stack_guard=guard)
                    # Determine the duration of the nested item as placed.
                    if isinstance(item, otio.schema.Stack) and item.source_range is not None:
                        dur_f = int(item.source_range.duration.value)
                    else:
                        _, _, _, _, dur_f = self.entry_range(producer_el, child)
                    if isinstance(item, otio.schema.Gap) and dur_f > 0:
                        item.source_range = trange(0, dur_f, self.fps)
                    track.append(item)
                total += dur_f

        # Shotcut/MLT tracks implicitly end at the tractor's out point. Pad
        # shorter tracks with a trailing Gap so every OTIO track matches the
        # MLT timeline duration exactly.
        if target_duration is not None and total < target_duration:
            pad = target_duration - total
            gap = otio.schema.Gap(
                source_range=trange(0, pad, self.fps),
                metadata={"mlt": safe_json({
                    "implicit_trailing_blank": True,
                    "length_frames": pad,
                })},
            )
            track.append(gap)
            track.metadata["mlt"]["trailing_blank_padded_frames"] = pad
        track.metadata["mlt"]["content_duration_frames"] = total
        return track

    def tractor_duration(self, tractor: ET.Element) -> int:
        out_v = tractor.attrib.get("out")
        in_v = tractor.attrib.get("in", "0")
        if out_v is not None:
            return self.pt(out_v) - self.pt(in_v) + 1
        # fall back to longest track
        best = 0
        for track_ref in tractor.findall("track"):
            pid = track_ref.attrib.get("producer")
            if pid is None:
                continue
            el = self.elements_by_id.get(pid)
            if el is None:
                continue
            if el.tag == "playlist":
                d = 0
                for c in el:
                    if c.tag == "blank":
                        d += self.pt(c.attrib.get("length", "0"))
                    elif c.tag == "entry":
                        child_el = self.elements_by_id.get(c.attrib.get("producer", ""))
                        if child_el is not None:
                            d += self.entry_range(child_el, c)[4]
                best = max(best, d)
        return best

    def _populate_tracks_from_tractor(self, stack: otio.schema.Stack, tractor: ET.Element, guard):
        stack.metadata.setdefault("mlt", {})
        total = self.tractor_duration(tractor)
        for idx, track_ref in enumerate(tractor.findall("track")):
            pid = track_ref.attrib.get("producer", "")
            if not pid:
                continue
            el = self.elements_by_id.get(pid)
            if el is None:
                continue
            if self.is_background_track(pid):
                stack.metadata["mlt"].setdefault("skipped_background_tracks", []).append(safe_json({
                    "index": idx, "producer": pid, "attributes": dict(track_ref.attrib)
                }))
                continue
            if el.tag == "playlist":
                track = self._build_track_from_playlist(
                    el, guard, track_ref.attrib, idx, target_duration=total
                )
            elif el.tag in ("chain", "producer"):
                # A raw producer used directly as a tractor track.
                track = otio.schema.Track(
                    name=props_of(el).get("shotcut:name") or pid,
                    kind=otio.schema.TrackKind.Audio if track_ref.attrib.get("hide") == "video" else otio.schema.TrackKind.Video,
                    metadata={"mlt": safe_json({
                        "producer": pid,
                        "track_ref": dict(track_ref.attrib),
                        "track_index": idx,
                    })},
                )
                length = self.producer_length(el)
                if length > 0:
                    fake_entry = ET.Element("entry", {"producer": pid, "in": "0", "out": str(length - 1)})
                    track.append(self.make_clip(pid, fake_entry))
                if total > length:
                    track.append(otio.schema.Gap(
                        source_range=trange(0, total - length, self.fps),
                        metadata={"mlt": {"implicit_trailing_blank": True, "length_frames": total - length}},
                    ))
            else:
                continue
            stack.append(track)

    # -- top level ----------------------------------------------------------
    def convert(self) -> otio.schema.Timeline:
        root = self.root
        tractor = None
        if "main_bin" in self.tractors:
            pass
        # Shotcut stores the timeline tractor as the last tractor with tracks
        # and matching root producer (or the only one).
        tractor_candidates = self.root.findall("tractor")
        for t in tractor_candidates:
            if len(t.findall("track")) >= 1:
                tractor = t
        if tractor is None and tractor_candidates:
            tractor = tractor_candidates[-1]

        timeline = otio.schema.Timeline(name=self.mlt_path.stem)
        timeline.global_start_time = rt(0, self.fps)
        duration_frames = self.tractor_duration(tractor) if tractor is not None else 0

        # ---- timeline-level metadata ----
        profile_attrs = dict(self.profile.attrib) if self.profile is not None else {}
        producers_meta = {}
        for tag in ("chain", "producer"):
            for el in self.root.findall(tag):
                eid = el.attrib.get("id")
                if not eid:
                    continue
                producers_meta[eid] = safe_json({
                    "type": tag,
                    "attributes": dict(el.attrib),
                    "properties": props_of(el),
                    "filters": [
                        {
                            "attributes": dict(f.attrib),
                            "properties": props_of(f),
                        }
                        for f in find_filter_list(el)
                    ],
                })

        transitions_meta = []
        if tractor is not None:
            for tr_el in tractor.findall("transition"):
                tprops = props_of(tr_el)
                entry = {
                    "id": tr_el.attrib.get("id"),
                    "attributes": dict(tr_el.attrib),
                    "properties": tprops,
                }
                for k in ("a_track", "b_track", "always_active", "disable", "compositing"):
                    if k in tr_el.attrib:
                        try:
                            entry[k] = int(tr_el.attrib[k])
                        except ValueError:
                            entry[k] = tr_el.attrib[k]
                transitions_meta.append(safe_json(entry))

        tractor_props = props_of(tractor) if tractor is not None else {}
        timeline.metadata["mlt"] = safe_json({
            "source_file": str(self.mlt_path),
            "root_attributes": dict(root.attrib),
            "profile": profile_attrs,
            "profile_parsed": {
                "frame_rate_num": self.fps_num,
                "frame_rate_den": self.fps_den,
                "fps": self.fps,
                "width": int(float(profile_attrs.get("width", 0) or 0)),
                "height": int(float(profile_attrs.get("height", 0) or 0)),
                "progressive": profile_attrs.get("progressive"),
                "sample_aspect_num": profile_attrs.get("sample_aspect_num"),
                "sample_aspect_den": profile_attrs.get("sample_aspect_den"),
                "display_aspect_num": profile_attrs.get("display_aspect_num"),
                "display_aspect_den": profile_attrs.get("display_aspect_den"),
                "colorspace": profile_attrs.get("colorspace"),
            },
            "tractor": {
                "id": tractor.attrib.get("id") if tractor is not None else None,
                "attributes": dict(tractor.attrib) if tractor is not None else {},
                "properties": tractor_props,
                "duration_frames": duration_frames,
                "tracks": [dict(t.attrib) for t in tractor.findall("track")] if tractor is not None else [],
                "filters": [
                    {"attributes": dict(f.attrib), "properties": props_of(f)}
                    for f in find_filter_list(tractor)
                ] if tractor is not None else [],
            },
            "transitions": transitions_meta,
            "producers": producers_meta,
            "bin": safe_json({
                pid: {
                    "attributes": dict(pl.attrib),
                    "properties": props_of(pl),
                    "entries": [dict(c.attrib) for c in pl if c.tag in ("entry", "blank")],
                }
                for pid, pl in self.playlists.items()
                if pid not in {t.attrib.get("producer") for t in (tractor.findall("track") if tractor is not None else [])}
                and pid != "background"
            }),
        })

        # timeline-level effects (tractor filters)
        for eff in self.effects_for(tractor):
            timeline.tracks.effects.append(eff)

        # ---- tracks ----
        if tractor is not None:
            self._populate_tracks_from_tractor(timeline.tracks, tractor, {("tractor", tractor.attrib.get("id", ""))})

        # ensure the OTIO stack itself is exactly the MLT timeline duration
        if duration_frames > 0:
            actual = timeline.tracks.available_range().duration
            if abs(actual.value - duration_frames) > 1e-6:
                timeline.metadata["mlt"]["timeline_duration_warning"] = {
                    "expected_frames": duration_frames,
                    "actual_frames": actual.value,
                }

        # ---- markers ----
        for m in parse_markers(tractor, self.fps_num, self.fps_den):
            marker = otio.schema.Marker(
                name=m["name"],
                marked_range=trange(m["start_frame"], m["duration_frames"], self.fps),
                color=m["color"],
                metadata={"mlt": safe_json({
                    "start": m["raw"].get("start"),
                    "end": m["raw"].get("end"),
                    "start_frame": m["start_frame"],
                    "end_frame": m["end_frame"],
                    "duration_frames": m["duration_frames"],
                    "color": m["raw"].get("color"),
                    "text": m["raw"].get("text"),
                    "index": m["index"],
                })},
            )
            timeline.tracks.markers.append(marker)

        return timeline

    def run(self):
        self.otio_dir.mkdir(parents=True, exist_ok=True)
        timeline = self.convert()
        otio.adapters.write_to_file(timeline, str(self.otio_path))
        return timeline


def default_output_path(mlt_path: Path) -> Path:
    return SCRIPT_DIR / (Path(mlt_path).stem + ".otio")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Translate a Shotcut/MLT .mlt project into an OpenTimelineIO .otio file."
    )
    parser.add_argument("input", help="Path to input .mlt project")
    parser.add_argument(
        "-o", "--output",
        help="Output .otio file or output directory. Default: <script_dir>/<input_stem>.otio",
    )
    parser.add_argument(
        "--same-dir",
        action="store_true",
        help="Write the .otio next to the input .mlt file instead of the export folder.",
    )
    args = parser.parse_args(argv)

    mlt_path = Path(args.input)
    if not mlt_path.is_file():
        parser.error(f"Input .mlt file not found: {mlt_path}")

    if args.output:
        out = Path(args.output)
        if out.exists() and out.is_dir() or str(args.output).endswith(os.sep) or out.suffix.lower() != ".otio":
            out = out / (mlt_path.stem + ".otio")
    elif args.same_dir:
        out = mlt_path.resolve().parent / (mlt_path.stem + ".otio")
    else:
        out = default_output_path(mlt_path)

    converter = MltToOtioConverter(mlt_path, out)
    timeline = converter.run()
    print(f"Wrote {out}")
    print(
        f"  timeline: {timeline.name!r}, tracks: {len(timeline.tracks)}, "
        f"duration: {timeline.duration().value:g} frames @ {converter.fps:g} fps"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
