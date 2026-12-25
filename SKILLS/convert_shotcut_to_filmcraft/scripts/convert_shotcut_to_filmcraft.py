#!/usr/bin/env python3
"""Convert a Shotcut/MLT project (.mlt) into a FilmCraft project (.fcproj).

Uses FilmCraft's local control server (headless) to build and save a valid
FilmCraft schema v19 project.  Originals are only read; media is referenced,
never copied.  Only Python's standard library is required.

By default the output .fcproj is written next to this script, named after the
input .mlt (for example horizontal.mlt -> horizontal.fcproj).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

TICKS_PER_SECOND = 254_016_000_000
FILMCRAFT_APP_DEFAULT = "/Applications/FilmCraft.app"
FILMCRAFT_BIN_DEFAULT = "/Applications/FilmCraft.app/Contents/MacOS/FilmCraft"

# MLT qtblend_mode integer -> FilmCraft Opacity blend option name.
QTBLEND_TO_FILMCRAFT = {
    0: "Normal",          # Source Over
    12: "Linear Dodge (Add)",  # Plus
    13: "Multiply",
    14: "Screen",
    15: "Overlay",
    16: "Darken",
    17: "Lighten",
    18: "Color Dodge",
    19: "Color Burn",
    20: "Hard Light",
    21: "Soft Light",
    22: "Difference",
    23: "Exclusion",
}

# Chain-level video filters we know how to translate.
SUPPORTED_FILTERS = {
    "avfilter.lut3d",
    "lut3d",
    "affine",
    "lift_gamma_gain",
    "brightness",
    "qtblend_mode",
    "qtblend",
}


class ConversionError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# MLT parsing
# ---------------------------------------------------------------------------

def parse_timecode_frames(value: str | None, fps_num: int, fps_den: int) -> int | None:
    """Parse MLT HH:MM:SS.mmm clock time to project frames (rounded)."""
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    fps = fps_num / fps_den
    if ":" in s:
        parts = s.split(":")
        if len(parts) != 3:
            raise ConversionError(f"Unsupported MLT time value: {value!r}")
        hours, minutes, secs = int(parts[0]), int(parts[1]), float(parts[2])
        seconds = hours * 3600 + minutes * 60 + secs
    else:
        seconds = float(s)
    return int(round(seconds * fps))


def frame_to_ticks(frame: int, fps_num: int, fps_den: int) -> int:
    return int(round(frame * TICKS_PER_SECOND * fps_den / fps_num))


def props_of(node: ET.Element) -> dict[str, str]:
    return {
        p.get("name", ""): (p.text or "")
        for p in node
        if p.tag == "property" and p.get("name")
    }


def resolve_resource(mlt_dir: Path, resource: str) -> Path:
    r = resource.strip()
    if r.startswith("file://"):
        r = r[len("file://"):]
    p = Path(r)
    if not p.is_absolute():
        p = mlt_dir / p
    return p.resolve()


def source_metadata(chain: ET.Element) -> tuple[int | None, int | None, tuple[int, int]]:
    props = props_of(chain)
    w = None
    h = None
    for key in ("meta.media.width", "meta.media.0.codec.width"):
        if props.get(key):
            try:
                w = int(float(props[key]))
                break
            except ValueError:
                pass
    for key in ("meta.media.height", "meta.media.0.codec.height"):
        if props.get(key):
            try:
                h = int(float(props[key]))
                break
            except ValueError:
                pass
    par = (1, 1)
    try:
        pn = int(float(props.get("meta.media.sample_aspect_num", "1") or 1))
        pd = int(float(props.get("meta.media.sample_aspect_den", "1") or 1))
        if pn > 0 and pd > 0:
            par = (pn, pd)
    except ValueError:
        pass
    return w, h, par


def parse_filter(node: ET.Element, fps_num: int, fps_den: int) -> dict[str, Any]:
    props = props_of(node)
    service = props.get("mlt_service") or props.get("service") or ""
    disabled = str(props.get("disable", "0")).strip().lower() in ("1", "true", "yes")
    f_in = parse_timecode_frames(node.get("in"), fps_num, fps_den)
    f_out = parse_timecode_frames(node.get("out"), fps_num, fps_den)
    return {
        "id": node.get("id"),
        "service": service,
        "shotcut": props.get("shotcut:filter"),
        "in": f_in,
        "out": f_out,
        "disabled": disabled,
        "props": props,
    }


def filter_overlaps(filter_info: dict[str, Any], src_in: int, src_out: int) -> bool:
    fi, fo = filter_info.get("in"), filter_info.get("out")
    if fi is None and fo is None:
        return True
    a = fi if fi is not None else fo
    b = fo if fo is not None else fi
    return not (b < src_in or a > src_out)


def parse_mlt(mlt_path: Path) -> dict[str, Any]:
    tree = ET.parse(mlt_path)
    root = tree.getroot()
    mlt_dir = mlt_path.resolve().parent

    prof = root.find("profile")
    if prof is None:
        raise ConversionError("File has no <profile>; not a Shotcut/MLT project")
    width = int(prof.get("width", "1920"))
    height = int(prof.get("height", "1080"))
    fps_num = int(prof.get("frame_rate_num", "30"))
    fps_den = int(prof.get("frame_rate_den", "1"))
    par_num = int(prof.get("sample_aspect_num", "1"))
    par_den = int(prof.get("sample_aspect_den", "1"))

    # Chains / producers by id
    chain_nodes: dict[str, ET.Element] = {}
    for node in root:
        if node.tag in ("chain", "producer") and node.get("id"):
            chain_nodes[node.get("id")] = node

    chains: dict[str, dict[str, Any]] = {}
    for cid, node in chain_nodes.items():
        props = props_of(node)
        resource = props.get("resource")
        if not resource:
            continue
        sw, sh, spar = source_metadata(node)
        filters = [parse_filter(f, fps_num, fps_den) for f in node if f.tag == "filter"]
        chains[cid] = {
            "id": cid,
            "resource": resource,
            "path": resolve_resource(mlt_dir, resource),
            "width": sw,
            "height": sh,
            "par": spar,
            "filters": filters,
            "props": props,
        }

    # Playlists
    playlists: dict[str, ET.Element] = {
        p.get("id"): p for p in root if p.tag == "playlist" and p.get("id")
    }
    playlist_props: dict[str, dict[str, str]] = {
        pid: props_of(node) for pid, node in playlists.items()
    }

    # Main tractor (last tractor is Shotcut's edit timeline; skip multitrack if present)
    tractors = [n for n in root if n.tag == "tractor"]
    if not tractors:
        raise ConversionError("File has no <tractor> timeline")
    tractor = tractors[-1] if len(tractors) > 1 else tractors[0]
    # Prefer the tractor titled Shotcut version if multiple
    for t in tractors:
        if "shotcut" in (t.get("title") or "").lower():
            tractor = t

    tractor_filters = [parse_filter(f, fps_num, fps_den) for f in tractor if f.tag == "filter"]
    if any(not f["disabled"] for f in tractor_filters):
        # Track/tractor-level filters live on the tractor in Shotcut (output filters).
        pass  # checked later with allow_unsupported policy

    # Timeline tracks
    track_nodes = [t for t in tractor if t.tag == "track"]
    playlists_in_order: list[dict[str, Any]] = []
    for tn in track_nodes:
        pid = tn.get("producer")
        if pid == "background" or pid not in playlists:
            continue
        pl = playlists[pid]
        props = playlist_props[pid]
        name = props.get("shotcut:name") or ""
        hide = (tn.get("hide") or "").strip().lower()
        is_video_prop = props.get("shotcut:video") == "1"
        is_audio_prop = props.get("shotcut:audio") == "1" or name.startswith("A")
        kind = "audio" if (is_audio_prop and not is_video_prop) or hide == "video" and not is_video_prop else "video"
        if name.startswith("A") and not is_video_prop:
            kind = "audio"
        playlists_in_order.append({
            "id": pid,
            "name": name,
            "kind": kind,
            "hide_video": hide == "video" and is_video_prop,
            "hide_audio": hide == "audio",
            "node": pl,
            "props": props,
        })

    if not playlists_in_order:
        raise ConversionError("No Shotcut timeline playlists found in tractor")

    # Build timeline entries with absolute track frame positions.
    tracks: list[dict[str, Any]] = []
    for order_index, plinfo in enumerate(playlists_in_order):
        kind = plinfo["kind"]
        pos = 0
        clips: list[dict[str, Any]] = []
        for child in plinfo["node"]:
            if child.tag == "blank":
                length = child.get("length")
                if length is None:
                    raise ConversionError("Blank without length")
                bl = parse_timecode_frames(length, fps_num, fps_den)
                pos += int(bl or 0)
            elif child.tag == "entry":
                prod = child.get("producer")
                if prod not in chains:
                    # Could reference a producer directly (image/colour); not media chain.
                    chain_node = chain_nodes.get(prod)
                    if chain_node is None:
                        raise ConversionError(f"Entry references unknown producer {prod!r}")
                    props = props_of(chain_node)
                    res = props.get("resource")
                    if not res:
                        raise ConversionError(f"Producer {prod!r} has no resource")
                    sw, sh, spar = source_metadata(chain_node)
                    chains[prod] = {
                        "id": prod,
                        "resource": res,
                        "path": resolve_resource(mlt_dir, res),
                        "width": sw,
                        "height": sh,
                        "par": spar,
                        "filters": [parse_filter(f, fps_num, fps_den) for f in chain_node if f.tag == "filter"],
                        "props": props,
                    }
                chain = chains[prod]
                src_in = parse_timecode_frames(child.get("in"), fps_num, fps_den) or 0
                src_out = parse_timecode_frames(child.get("out"), fps_num, fps_den)
                if src_out is None:
                    # Fall back to chain length/out
                    length = chain["props"].get("length") or chain_node_attr(chain_nodes.get(prod), "out")
                    src_out = parse_timecode_frames(length, fps_num, fps_den)
                    if src_out is not None:
                        src_out -= 1
                if src_out is None or src_out < src_in:
                    raise ConversionError(f"Entry {prod} has invalid in/out")
                dur = src_out - src_in + 1
                active_filters = []
                for f in chain["filters"]:
                    if f["disabled"]:
                        continue
                    if filter_overlaps(f, src_in, src_out):
                        active_filters.append(f)
                if chain.get("width") is None or chain.get("height") is None:
                    raise ConversionError(
                        f"Missing source dimensions metadata for {chain['resource']!r}; "
                        "use a Shotcut-generated MLT or add meta.media.width/height"
                    )
                if not chain["path"].exists():
                    raise ConversionError(f"Media file not found: {chain['path']}")
                clips.append({
                    "start": pos,
                    "dur": dur,
                    "src_in": src_in,
                    "src_out": src_out,
                    "prod": prod,
                    "resource": chain["resource"],
                    "path_obj": chain["path"],
                    "width": chain["width"],
                    "height": chain["height"],
                    "par": chain["par"],
                    "effects": active_filters,
                })
                pos += dur
        tracks.append({
            "order": order_index,
            "id": plinfo["id"],
            "name": plinfo["name"],
            "kind": kind,
            "hide_video": plinfo["hide_video"],
            "hide_audio": plinfo["hide_audio"],
            "clips": clips,
            "total": pos,
        })

    video_tracks = [t for t in tracks if t["kind"] == "video"]
    audio_tracks = [t for t in tracks if t["kind"] == "audio"]
    # Original Single-tractor timeline length (inclusive out -> +1 frame)
    timeline_out = parse_timecode_frames(tractor.get("out"), fps_num, fps_den)
    if timeline_out is not None:
        total_frames = timeline_out + 1
    else:
        total_frames = max((t["total"] for t in tracks), default=0)

    unsupported_visual_filters: list[str] = []
    for tr in tracks:
        for c in tr["clips"]:
            for f in c["effects"]:
                svc = f["service"]
                if svc not in SUPPORTED_FILTERS:
                    unsupported_visual_filters.append(f"{c['prod']}:{svc}")
    for f in tractor_filters:
        if not f["disabled"] and f["service"] not in SUPPORTED_FILTERS:
            unsupported_visual_filters.append(f"tractor:{f['service']}")

    return {
        "path": mlt_path.resolve(),
        "dir": mlt_dir,
        "width": width,
        "height": height,
        "fps_num": fps_num,
        "fps_den": fps_den,
        "par": (par_num, par_den),
        "tracks": tracks,
        "video_tracks": video_tracks,
        "audio_tracks": audio_tracks,
        "total_frames": total_frames,
        "tractor_filters": [f for f in tractor_filters if not f["disabled"]],
        "unsupported_filters": unsupported_visual_filters,
    }


def chain_node_attr(node: ET.Element | None, attr: str) -> str | None:
    return node.get(attr) if node is not None else None


# ---------------------------------------------------------------------------
# FilmCraft control client
# ---------------------------------------------------------------------------

class FilmCraftControl:
    def __init__(self, port: int, token: str, timeout: float = 300.0):
        self.port = port
        self.token = token
        self.timeout = timeout
        self._id = 0

    def raw(self, method: str, params: dict[str, Any] | None = None,
            timeout: float | None = None) -> dict[str, Any]:
        self._id += 1
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.settimeout(timeout if timeout is not None else self.timeout)
        try:
            f = s.makefile("rwb")
            msg = {
                "id": self._id,
                "method": method,
                "params": params or {},
                "token": self.token,
            }
            f.write((json.dumps(msg) + "\n").encode())
            f.flush()
            line = f.readline()
            if not line:
                raise RuntimeError("FilmCraft control: empty reply")
            return json.loads(line)
        finally:
            s.close()

    def cmd(self, command: str, params: dict[str, Any] | None = None) -> Any:
        r = self.raw("engine.execute", {"command": command, "params": params or {}})
        if not r.get("ok"):
            raise ConversionError(f"FilmCraft command {command} failed: {r}")
        return r.get("result")


class ControlServer:
    """Starts an isolated headless FilmCraft instance and stops it afterwards."""

    def __init__(self, app_path: str, keep_data: bool = False):
        self.app_path = app_path
        self.keep_data = keep_data
        self.port: int | None = None
        self.token = secrets.token_hex(32)
        self.data_dir: Path | None = None
        self.pid: int | None = None
        self.client: FilmCraftControl | None = None

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _find_pid(self) -> int | None:
        # Avoid pgrep regex quirks across platforms: match the exact control
        # port in `ps` output, which also cannot hit an unrelated FilmCraft GUI.
        try:
            out = subprocess.check_output(
                ["ps", "-axo", "pid=,args="],
                text=True, stderr=subprocess.DEVNULL,
            )
        except Exception:
            return None
        needle_a = f"--empty --control {self.port}"
        needle_b = f"--control {self.port}"
        for line in out.splitlines():
            if "FilmCraft" not in line:
                continue
            if needle_a in line or needle_b in line:
                try:
                    return int(line.strip().split(None, 1)[0])
                except (ValueError, IndexError):
                    continue
        return None

    def __enter__(self) -> FilmCraftControl:
        if not Path(self.app_path).exists():
            raise ConversionError(f"FilmCraft app not found: {self.app_path}")
        self.port = self._free_port()
        self.data_dir = Path(tempfile.mkdtemp(prefix="fc_convert_"))
        args = [
            "open", "-n", self.app_path,
            "--env", f"FILMCRAFT_CONTROL_TOKEN={self.token}",
            "--env", f"FILMCRAFT_DATA_DIR={self.data_dir}",
            "--args", "--empty", "--control", str(self.port), "--no-recover",
        ]
        subprocess.run(args, check=True)
        self.client = FilmCraftControl(self.port, self.token)
        deadline = time.time() + 30.0
        last_err: Exception | None = None
        while time.time() < deadline:
            self.pid = self.pid or self._find_pid()
            try:
                r = self.client.raw("engine.execute", {"command": "project.inspect", "params": {}}, timeout=10)
                if r.get("ok"):
                    return self.client
            except Exception as e:  # noqa: BLE001
                last_err = e
            time.sleep(0.25)
        self._stop()
        raise ConversionError(f"FilmCraft control server did not become ready: {last_err}")

    def _stop(self) -> None:
        if self.pid is None:
            self.pid = self._find_pid()
        if self.pid is not None:
            try:
                os.kill(self.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(40):
                try:
                    os.kill(self.pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.pid = None
        if self.data_dir and self.data_dir.exists() and not self.keep_data:
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop()


# ---------------------------------------------------------------------------
# Filter conversion math / mapping
# ---------------------------------------------------------------------------

def rect_motion(rect_str: str, seq_w: int, seq_h: int, src_w: int, src_h: int,
                src_par: tuple[int, int], seq_par: tuple[int, int],
                halign: str = "center", valign: str = "middle") -> tuple[list[float], float, float | None]:
    """Translate Shotcut affine transition.rect into FilmCraft Motion position/scale.

    Shotcut affine (fill=1, distort=0) contains the source picture in rect,
    preserving aspect, aligned per halign/valign. Returns (position, scale_percent, rect_opacity).
    """
    vals = rect_str.replace("/", " ").replace(":", " ").replace("x", " ").split()
    if len(vals) < 4:
        raise ConversionError(f"Unsupported affine rect: {rect_str!r}")
    x, y, rw, rh = [float(v) for v in vals[:4]]
    opacity = float(vals[4]) if len(vals) >= 5 else 1.0
    # Use percentages if Shotcut stored percentages (contains '%')
    if "%" in rect_str:
        x, rw = x / 100.0 * seq_w, rw / 100.0 * seq_w
        y, rh = y / 100.0 * seq_h, rh / 100.0 * seq_h
    src_disp_w = src_w * (src_par[0] / src_par[1]) / (seq_par[0] / seq_par[1])
    src_disp_h = float(src_h)
    fit = min(rw / src_disp_w, rh / src_disp_h)
    dw, dh = src_disp_w * fit, src_disp_h * fit
    if halign == "left":
        dx = x
    elif halign == "right":
        dx = x + rw - dw
    else:
        dx = x + (rw - dw) / 2.0
    if valign == "top":
        dy = y
    elif valign == "bottom":
        dy = y + rh - dh
    else:
        dy = y + (rh - dh) / 2.0
    pos = [dx + dw / 2.0, dy + dh / 2.0]
    return pos, fit * 100.0, opacity


def lift_gamma_gain_to_levels(props: dict[str, str]) -> dict[str, float]:
    lifts = [float(props.get(f"lift_{c}", "0") or 0) for c in "rgb"]
    gammas = [float(props.get(f"gamma_{c}", "1") or 1) for c in "rgb"]
    gains = [float(props.get(f"gain_{c}", "1") or 1) for c in "rgb"]
    if max(lifts) - min(lifts) > 1e-9 or max(gammas) - min(gammas) > 1e-9 or max(gains) - min(gains) > 1e-9:
        raise ConversionError("Per-channel lift/gamma/gain is not supported by FilmCraft Levels")
    lift, gamma, gain = lifts[0], gammas[0], gains[0]
    if abs(lift) > 1e-9:
        raise ConversionError("lift_gamma_gain with non-zero lift has no exact Levels mapping")
    if gamma <= 1e-9 or gain <= 1e-9:
        raise ConversionError("Invalid lift_gamma_gain gamma/gain")
    exponent = 1.0 / gamma
    params = {
        "in_black": 0.0,
        "in_white": 255.0,
        "out_black": 0.0,
        "out_white": 255.0,
        "gamma": 100.0 / exponent,
    }
    if gain >= 1.0:
        # (gain*x)^exponent, clipped at 1
        params["in_white"] = 255.0 / gain
    else:
        # (gain*x)^exponent = gain^exponent * x^exponent
        params["out_white"] = 255.0 * (gain ** exponent)
    return params


def convert_project(mlt_path: Path, out_path: Path, app_path: str,
                    allow_unsupported: bool = False,
                    keep_data: bool = False,
                    verbose: bool = False) -> dict[str, Any]:
    project = parse_mlt(mlt_path)
    if project["unsupported_filters"] and not allow_unsupported:
        raise ConversionError(
            "Unsupported active filter(s): " + ", ".join(project["unsupported_filters"]) +
            ". Use --allow-unsupported to skip them."
        )
    if project["tractor_filters"] and not allow_unsupported:
        raise ConversionError(
            "Active tractor/output filters are not supported: " +
            ", ".join(f["service"] for f in project["tractor_filters"])
        )

    fps_num, fps_den = project["fps_num"], project["fps_den"]
    fps = fps_num / fps_den
    seq_w, seq_h = project["width"], project["height"]
    seq_par = project["par"]
    video_tracks = project["video_tracks"]
    standalone_audio_tracks = project["audio_tracks"]
    num_video = len(video_tracks)
    num_audio = num_video + len(standalone_audio_tracks)
    if num_video == 0:
        raise ConversionError("Timeline has no video tracks; audio-only MLT is not supported")
    # FilmCraft names a project after its saved file; this is the initial name.
    project_name = mlt_path.stem or "converted"
    sequence_name = "Sequence 01"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Media paths in deterministic first-appearance order.
    media_paths: list[str] = []
    for tr in video_tracks + standalone_audio_tracks:
        for c in tr["clips"]:
            sp = str(c["path_obj"])
            if sp not in media_paths:
                media_paths.append(sp)

    mapping: list[dict[str, Any]] = []
    lut_cache: dict[str, str] = {}

    with ControlServer(app_path, keep_data=keep_data) as fc:
        fc.cmd("file.newProject", {"name": project_name})
        fc.cmd("file.newSequence", {
            "name": sequence_name,
            "width": seq_w,
            "height": seq_h,
            "fps": fps,
            "sampleRate": 48000,
            "video": num_video,
            "audio": num_audio,
            "mix": "Stereo",
        })

        imported: dict[str, int] = {}
        if media_paths:
            imp = fc.cmd("file.import", {"paths": media_paths})
            if imp.get("errors"):
                raise ConversionError(f"FilmCraft import errors: {imp['errors']}")
            imported = dict(zip(media_paths, imp["items"]))
            if verbose:
                print(f"Imported {len(imported)} media items", file=sys.stderr)

        # LUTs: import each unique .cube once.
        for tr in video_tracks + standalone_audio_tracks:
            for c in tr["clips"]:
                for eff in c["effects"]:
                    if eff["service"] in ("avfilter.lut3d", "lut3d"):
                        props = eff["props"]
                        lut_val = props.get("av.file") or props.get("file") or props.get("resource")
                        if not lut_val:
                            raise ConversionError("LUT filter without file property")
                        lut_path = resolve_resource(project["dir"], lut_val)
                        if not lut_path.exists():
                            raise ConversionError(f"LUT file not found: {lut_path}")
                        key = str(lut_path)
                        if key not in lut_cache:
                            res = fc.cmd("lut.import", {
                                "path": key,
                                "name": lut_path.stem,
                            })
                            lut_cache[key] = res["ref"]
                            if verbose:
                                print(f"Imported LUT {lut_path.name} -> {res['ref']}", file=sys.stderr)

        # Helper to place a clip and apply its video effects.
        def apply_video_effects(clip_id: int, c: dict[str, Any], tr: dict[str, Any]) -> list[str]:
            services = [e["service"] for e in c["effects"]]
            applied: list[str] = []
            src_w, src_h, src_par = c["width"], c["height"], c["par"]
            # Fit source to sequence frame as Shotcut does (contain).
            src_disp_w = src_w * (src_par[0] / src_par[1]) / (seq_par[0] / seq_par[1])
            fit = min(seq_w / src_disp_w, seq_h / src_h)
            rect_effect = None
            for e in c["effects"]:
                if e["service"] == "affine":
                    rect_effect = e
            if rect_effect is not None:
                p = rect_effect["props"]
                if str(p.get("transition.distort", "0")) not in ("0", ""):
                    raise ConversionError("affine filter with distort=1 is not supported")
                pos, scale_pct, rect_opacity = rect_motion(
                    p.get("transition.rect", "0%/0%:100%x100%:100%"),
                    seq_w, seq_h, src_w, src_h, src_par, seq_par,
                    p.get("transition.halign", "center"),
                    p.get("transition.valign", "middle"),
                )
                # Shotcut affine rect opacity: its own alpha. Map as clip opacity if <1.
                if rect_opacity is not None and rect_opacity < 0.9999:
                    fc.cmd("effects.setParam", {
                        "clip": clip_id, "effect": "opacity", "param": "opacity",
                        "value": max(0.0, min(100.0, rect_opacity * 100.0)),
                    })
            else:
                pos = [seq_w / 2.0, seq_h / 2.0]
                scale_pct = fit * 100.0
            fc.cmd("effects.setParam", {"clip": clip_id, "effect": "motion", "param": "position", "value": pos})
            fc.cmd("effects.setParam", {"clip": clip_id, "effect": "motion", "param": "scale", "value": scale_pct})

            for e in c["effects"]:
                svc = e["service"]
                p = e["props"]
                if svc in ("avfilter.lut3d", "lut3d"):
                    lut_key = str(resolve_resource(project["dir"], p.get("av.file") or p.get("file") or p.get("resource")))
                    fc.cmd("effects.apply", {"clip": clip_id, "effect": "lumetri"})
                    fc.cmd("lumetri.setInputLut", {"clip": clip_id, "lut": lut_cache[lut_key]})
                    applied.append("LUT->lumetri")
                elif svc == "lift_gamma_gain":
                    params = lift_gamma_gain_to_levels(p)
                    fc.cmd("effects.apply", {"clip": clip_id, "effect": "levels"})
                    for k, v in params.items():
                        fc.cmd("effects.setParam", {"clip": clip_id, "effect": "levels", "param": k, "value": v})
                    applied.append("lift_gamma_gain->levels")
                elif svc == "brightness":
                    alpha_raw = p.get("alpha", p.get("opacity", "1"))
                    try:
                        alpha = float(alpha_raw)
                    except ValueError:
                        alpha = 1.0
                    level = float(p.get("level", "1") or 1)
                    if abs(level - 1.0) > 1e-6:
                        if allow_unsupported:
                            print(f"WARNING: skipping brightness level={level} (only alpha/opacity mapped)",
                                  file=sys.stderr)
                        else:
                            raise ConversionError("brightness filter with level != 1 is not supported")
                    opacity_pct = max(0.0, min(100.0, alpha * 100.0))
                    fc.cmd("effects.setParam", {
                        "clip": clip_id, "effect": "opacity", "param": "opacity", "value": opacity_pct,
                    })
                    applied.append(f"brightness->opacity({opacity_pct:g}%)")
                elif svc in ("qtblend_mode", "qtblend"):
                    mode = int(float(p.get("mode", "0") or 0))
                    if mode not in QTBLEND_TO_FILMCRAFT:
                        if allow_unsupported:
                            print(f"WARNING: skipping unsupported qtblend mode {mode}", file=sys.stderr)
                            continue
                        raise ConversionError(f"Unsupported qtblend_mode mode {mode}")
                    blend_name = QTBLEND_TO_FILMCRAFT[mode]
                    fc.cmd("effects.setParam", {
                        "clip": clip_id, "effect": "opacity", "param": "blend", "value": blend_name,
                    })
                    applied.append(f"qtblend_mode({mode})->blend({blend_name})")
                elif svc == "affine":
                    applied.append(f"affine->motion(pos={pos},scale={scale_pct:.4f})")
                elif svc not in SUPPORTED_FILTERS:
                    print(f"WARNING: skipped unsupported filter {svc}", file=sys.stderr)
            return applied

        # Place video tracks and their linked audio tracks.
        for vi, tr in enumerate(video_tracks, start=1):
            v_track = f"V{vi}"
            a_track = f"A{vi}"
            for ci, c in enumerate(tr["clips"]):
                item_id = imported[str(c["path_obj"])]
                r = fc.cmd("timeline.place", {
                    "item": item_id,
                    "track": v_track,
                    "audioTrack": a_track,
                    "time": frame_to_ticks(c["start"], fps_num, fps_den),
                    "insert": False,
                    "sourceIn": frame_to_ticks(c["src_in"], fps_num, fps_den),
                    "duration": frame_to_ticks(c["dur"], fps_num, fps_den),
                    "video": True,
                    "audio": True,
                })
                video_clip_id = r["clips"][0]
                audio_clip_id = r["clips"][1] if len(r["clips"]) > 1 else None
                applied = apply_video_effects(video_clip_id, c, tr)
                mapping.append({
                    "track": v_track, "track_index": vi, "clip_index": ci,
                    "prod": c["prod"], "resource": c["resource"],
                    "item": item_id, "video_clip": video_clip_id, "audio_clip": audio_clip_id,
                    "start_frame": c["start"], "duration_frames": c["dur"],
                    "source_in_frame": c["src_in"], "applied": applied,
                })
                if verbose:
                    print(f"{v_track} clip {ci+1}/{len(tr['clips'])} @ {c['start']} +{c['dur']} "
                          f"({Path(c['resource']).name})", file=sys.stderr)

            if tr.get("hide_video"):
                fc.cmd("timeline.setTrack", {"track": v_track, "enabled": False})
            if tr.get("hide_audio"):
                fc.cmd("timeline.setTrack", {"track": a_track, "muted": True})

        # Standalone Shotcut audio tracks -> extra FilmCraft audio-only tracks.
        for ai, tr in enumerate(standalone_audio_tracks, start=num_video + 1):
            a_track = f"A{ai}"
            for ci, c in enumerate(tr["clips"]):
                item_id = imported[str(c["path_obj"])]
                r = fc.cmd("timeline.place", {
                    "item": item_id,
                    "track": a_track,
                    "audioTrack": a_track,
                    "time": frame_to_ticks(c["start"], fps_num, fps_den),
                    "insert": False,
                    "sourceIn": frame_to_ticks(c["src_in"], fps_num, fps_den),
                    "duration": frame_to_ticks(c["dur"], fps_num, fps_den),
                    "video": False,
                    "audio": True,
                })
                audio_clip_id = r["clips"][0] if r.get("clips") else None
                mapping.append({
                    "track": a_track, "track_index": ai, "clip_index": ci,
                    "prod": c["prod"], "resource": c["resource"],
                    "item": item_id, "video_clip": None, "audio_clip": audio_clip_id,
                    "start_frame": c["start"], "duration_frames": c["dur"],
                    "source_in_frame": c["src_in"], "applied": [],
                })
            if tr.get("hide_audio"):
                fc.cmd("timeline.setTrack", {"track": a_track, "muted": True})

        # Save.
        save_result = fc.cmd("file.saveAs", {"path": str(out_path.resolve())})
        if verbose:
            print(f"Saved {out_path} ({out_path.stat().st_size} bytes)", file=sys.stderr)
        pi = fc.cmd("project.inspect", {})
        seq = fc.cmd("sequence.inspect", {})

        # Reopen validation (missing media, schema).
        reopen = fc.cmd("file.open", {"path": str(out_path.resolve())})
        if reopen.get("missingMedia", 0) != 0:
            raise ConversionError(f"Saved project has missing media: {reopen}")
        pi2 = fc.cmd("project.inspect", {})

    return {
        "input": str(mlt_path.resolve()),
        "output": str(out_path.resolve()),
        "project_name": pi2.get("name"),
        "sequence_frames_expected": project["total_frames"],
        "sequence_summary": {
            "video_tracks": [
                {
                    "name": t.get("name"), "enabled": t.get("enabled"),
                    "clips": len(t.get("items", [])),
                    "frames_end": max((i.get("endFrame", 0) for i in t.get("items", [])), default=0),
                }
                for t in seq.get("video", [])
            ],
            "audio_tracks": [
                {
                    "name": t.get("name"), "enabled": t.get("enabled"),
                    "clips": len(t.get("items", [])),
                    "frames_end": max((i.get("endFrame", 0) for i in t.get("items", [])), default=0),
                }
                for t in seq.get("audio", [])
            ],
        },
        "clips": mapping,
        "luts_used": len(lut_cache),
        "reopen": reopen,
        "save_result": save_result,
    }


def main(argv: list[str] | None = None) -> int:
    script_dir = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(
        description="Convert a Shotcut/MLT .mlt project into a FilmCraft .fcproj project. "
                    "Originals are read-only; media is referenced, not copied."
    )
    ap.add_argument("mlt", type=Path, help="Path to input Shotcut/MLT .mlt file")
    ap.add_argument("--out-dir", type=Path, default=script_dir,
                    help=f"Output directory (default: script directory {script_dir})")
    ap.add_argument("--output", type=Path, default=None,
                    help="Exact output .fcproj path (overrides --out-dir)")
    ap.add_argument("--force", action="store_true", help="Overwrite output if it exists")
    ap.add_argument("--filmcraft-app", default=FILMCRAFT_APP_DEFAULT,
                    help="Path to FilmCraft.app")
    ap.add_argument("--allow-unsupported", action="store_true",
                    help="Skip unknown active filters with warnings instead of failing")
    ap.add_argument("--keep-data", action="store_true",
                    help="Keep temporary FilmCraft data dir (for debugging)")
    ap.add_argument("--quiet", action="store_true", help="Do not print human summary")
    ap.add_argument("--verbose", action="store_true", help="Verbose progress on stderr")
    args = ap.parse_args(argv)

    mlt_path = args.mlt.expanduser().resolve()
    if not mlt_path.is_file():
        print(f"error: input not found: {mlt_path}", file=sys.stderr)
        return 2
    if args.output is not None:
        out_path = args.output.expanduser().resolve()
    else:
        out_dir = args.out_dir.expanduser().resolve()
        out_path = out_dir / f"{mlt_path.stem}.fcproj"
    if out_path.exists() and not args.force:
        print(f"error: output exists (use --force to overwrite): {out_path}", file=sys.stderr)
        return 2

    try:
        result = convert_project(
            mlt_path, out_path, args.filmcraft_app,
            allow_unsupported=args.allow_unsupported,
            keep_data=args.keep_data,
            verbose=args.verbose,
        )
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 1

    if not args.quiet:
        print(f"Saved FilmCraft project: {result['output']}")
        print(f"Project name: {result['project_name']}")
        print(f"Clips placed: {len(result['clips'])}; LUTs imported: {result['luts_used']}")
        print(f"Reopen: missingMedia={result['reopen'].get('missingMedia', 0)}, "
              f"schema={result['reopen'].get('schemaVersion')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
