from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import webview


APP_TITLE = "MKV Pair Muxer"
WINDOW = None


def natural_key(value: str):
    return [
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", value)
    ]


def common_mkvmerge_paths() -> list[Path]:
    paths: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(env_name)
        if not root:
            continue
        root_path = Path(root)
        paths.extend(
            [
                root_path / "MKVToolNix" / "mkvmerge.exe",
                root_path / "Programs" / "MKVToolNix" / "mkvmerge.exe",
            ]
        )
    return paths


def find_mkvmerge() -> str | None:
    found = shutil.which("mkvmerge")
    if found:
        return found

    if os.name == "nt":
        for candidate in common_mkvmerge_paths():
            if candidate.is_file():
                return str(candidate)

    return None


def unique_output_path(path: Path) -> Path:
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    parent = path.parent

    index = 2
    while True:
        candidate = parent / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name)
    name = name.strip().rstrip(". ")
    return name or "muxed"


def js_status(message: str, kind: str = "info"):
    global WINDOW
    if WINDOW is None:
        return
    try:
        WINDOW.evaluate_js(
            f"window.setStatus({json.dumps(message)}, {json.dumps(kind)});"
        )
    except Exception:
        pass


def js_progress(done: int, total: int, message: str):
    global WINDOW
    if WINDOW is None:
        return
    try:
        WINDOW.evaluate_js(
            f"window.setProgress({int(done)}, {int(total)}, {json.dumps(message)});"
        )
    except Exception:
        pass


class Api:
    def __init__(self):
        self.folder_a: str | None = None
        self.folder_b: str | None = None
        self.output_folder: str | None = None
        self.mkvmerge_path: str | None = find_mkvmerge()

    def get_state(self):
        return {
            "folderA": self.folder_a,
            "folderB": self.folder_b,
            "outputFolder": self.output_folder,
            "mkvmerge": self.mkvmerge_path,
        }

    def choose_folder(self, side: str):
        global WINDOW
        result = WINDOW.create_file_dialog(
            webview.FOLDER_DIALOG,
            allow_multiple=False,
        )
        if not result:
            return {"cancelled": True}

        folder = str(Path(result[0]).resolve())

        if side == "a":
            self.folder_a = folder
            # Always move the default output directory together with Folder A.
            # This also fixes the case where Folder A is changed after it was
            # already selected once.
            self.output_folder = str(Path(folder) / "MUXED")
        elif side == "b":
            self.folder_b = folder
        elif side == "output":
            self.output_folder = folder
        else:
            raise ValueError("Unknown folder type.")

        files = self.scan_folder(folder) if side in ("a", "b") else []
        tracks = []
        track_error = None
        if side in ("a", "b") and files:
            try:
                tracks = self.probe_tracks(files[0]["path"])
            except Exception as exc:
                track_error = str(exc)

        return {
            "cancelled": False,
            "folder": folder,
            "files": files,
            "tracks": tracks,
            "trackError": track_error,
            "outputFolder": self.output_folder,
        }

    def scan_folder(self, folder: str):
        root = Path(folder)
        if not root.is_dir():
            return []

        files = sorted(
            (p for p in root.iterdir() if p.is_file() and p.suffix.lower() == ".mkv"),
            key=lambda p: natural_key(p.name),
        )

        return [
            {
                "name": p.name,
                "path": str(p.resolve()),
                "size": p.stat().st_size,
                "number": str(i),
                "selected": True,
            }
            for i, p in enumerate(files, start=1)
        ]

    def probe_tracks(self, file_path: str):
        mkvmerge = self.mkvmerge_path or find_mkvmerge()
        if not mkvmerge:
            raise RuntimeError(
                "mkvmerge was not found. Select mkvmerge.exe first."
            )

        path = Path(file_path)
        if not path.is_file():
            raise RuntimeError(f"File does not exist: {path}")

        result = subprocess.run(
            [mkvmerge, "-J", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode != 0:
            raise RuntimeError(
                (result.stderr or result.stdout or "Failed to read MKV tracks.").strip()
            )

        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"mkvmerge returned invalid JSON: {exc}") from exc

        tracks = []
        for track in data.get("tracks", []):
            props = track.get("properties") or {}
            track_type = str(track.get("type") or "unknown")
            details = []

            if track_type == "video":
                dims = props.get("pixel_dimensions")
                if dims:
                    details.append(str(dims))
            elif track_type == "audio":
                channels = props.get("audio_channels")
                if channels:
                    details.append(f"{channels} ch")
                sample_rate = props.get("audio_sampling_frequency")
                if sample_rate:
                    try:
                        details.append(f"{int(sample_rate) // 1000} kHz")
                    except Exception:
                        pass

            language = (
                props.get("language_ietf")
                or props.get("language")
                or ""
            )
            name = props.get("track_name") or ""

            tracks.append(
                {
                    "id": int(track.get("id", 0)),
                    "type": track_type,
                    "codec": str(track.get("codec") or ""),
                    "language": str(language),
                    "name": str(name),
                    "details": " • ".join(details),
                    "default": bool(props.get("default_track", False)),
                    "forced": bool(props.get("forced_track", False)),
                    "selected": True,
                }
            )

        return sorted(tracks, key=lambda x: x["id"])

    def probe_folder_tracks(self, side: str):
        folder = self.folder_a if side == "a" else self.folder_b if side == "b" else None
        if not folder:
            return {"ok": False, "error": "Select a folder first."}

        files = self.scan_folder(folder)
        if not files:
            return {"ok": False, "error": "There are no MKV files in this folder."}

        try:
            tracks = self.probe_tracks(files[0]["path"])
            return {
                "ok": True,
                "tracks": tracks,
                "sample": files[0]["name"],
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _build_input_args(self, file_path: Path, tracks: list[dict[str, Any]]):
        if not tracks:
            raise RuntimeError(
                f"No track selection is available for source: {file_path.name}"
            )

        selected = [t for t in tracks if t.get("selected")]
        if not selected:
            raise RuntimeError(
                f"All tracks are disabled for source: {file_path.name}"
            )

        by_type: dict[str, list[str]] = {
            "video": [],
            "audio": [],
            "subtitles": [],
            "buttons": [],
        }
        for track in selected:
            track_type = str(track.get("type") or "")
            if track_type in by_type:
                by_type[track_type].append(str(int(track.get("id"))))

        args: list[str] = []
        if by_type["video"]:
            args += ["--video-tracks", ",".join(by_type["video"])]
        else:
            args += ["--no-video"]

        if by_type["audio"]:
            args += ["--audio-tracks", ",".join(by_type["audio"])]
        else:
            args += ["--no-audio"]

        if by_type["subtitles"]:
            args += ["--subtitle-tracks", ",".join(by_type["subtitles"])]
        else:
            args += ["--no-subtitles"]

        if by_type["buttons"]:
            args += ["--button-tracks", ",".join(by_type["buttons"])]
        else:
            args += ["--no-buttons"]

        args.append(str(file_path))
        return args

    def choose_mkvmerge(self):
        global WINDOW
        if os.name == "nt":
            file_types = ("mkvmerge.exe (*.exe)", "All files (*.*)")
        else:
            file_types = ("All files (*.*)",)

        result = WINDOW.create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=file_types,
        )
        if not result:
            return {"cancelled": True, "path": self.mkvmerge_path}

        path = Path(result[0]).resolve()
        if not path.is_file():
            return {"cancelled": False, "error": "The selected file does not exist."}

        self.mkvmerge_path = str(path)
        return {"cancelled": False, "path": self.mkvmerge_path}

    def test_mkvmerge(self):
        path = self.mkvmerge_path or find_mkvmerge()
        if not path:
            return {
                "ok": False,
                "message": "mkvmerge was not found. Install MKVToolNix or select mkvmerge.exe.",
            }

        try:
            result = subprocess.run(
                [path, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as exc:
            return {"ok": False, "message": f"Failed to run mkvmerge: {exc}"}

        if result.returncode != 0:
            return {
                "ok": False,
                "message": (result.stderr or result.stdout or "mkvmerge returned an error.").strip(),
            }

        self.mkvmerge_path = path
        return {"ok": True, "message": result.stdout.strip(), "path": path}

    def start_mux(self, payload: dict[str, Any]):
        try:
            return self._start_mux(payload)
        except Exception as exc:
            js_status(f"Error: {exc}", "error")
            return {"ok": False, "error": str(exc)}

    def _start_mux(self, payload: dict[str, Any]):
        mkvmerge = self.mkvmerge_path or find_mkvmerge()
        if not mkvmerge:
            raise RuntimeError(
                "mkvmerge was not found. Install MKVToolNix or select mkvmerge.exe."
            )

        output_folder = payload.get("outputFolder") or self.output_folder
        if not output_folder:
            raise RuntimeError("Select an output folder.")

        out_dir = Path(output_folder)
        out_dir.mkdir(parents=True, exist_ok=True)

        mode = payload.get("mode", "pair")
        overwrite = bool(payload.get("overwrite", False))
        items_a = [x for x in payload.get("itemsA", []) if x.get("selected")]
        items_b = [x for x in payload.get("itemsB", []) if x.get("selected")]
        tracks_a = payload.get("tracksA", [])
        tracks_b = payload.get("tracksB", [])

        if items_a and not any(t.get("selected") for t in tracks_a):
            raise RuntimeError("Folder A: select at least one track (video/audio/subtitles).")
        if items_b and not any(t.get("selected") for t in tracks_b):
            raise RuntimeError("Folder B: select at least one track (video/audio/subtitles).")

        for item in items_a + items_b:
            p = Path(str(item.get("path", "")))
            if not p.is_file():
                raise RuntimeError(f"File does not exist: {p}")

        if mode == "pair":
            jobs = self._build_pair_jobs(
                items_a, items_b, out_dir, overwrite, tracks_a, tracks_b
            )
        elif mode == "single":
            jobs = self._build_single_job(
                items_a,
                items_b,
                out_dir,
                str(payload.get("singleName") or "merged.mkv"),
                overwrite,
                tracks_a,
                tracks_b,
            )
        else:
            raise RuntimeError("Unknown muxing mode.")

        if not jobs:
            raise RuntimeError("No jobs to process.")

        js_status(f"Started. Number of jobs: {len(jobs)}", "info")
        results = []

        for index, job in enumerate(jobs, start=1):
            out_path: Path = job["output"]
            inputs: list[dict[str, Any]] = job["inputs"]

            js_progress(
                index - 1,
                len(jobs),
                f"{index}/{len(jobs)} — {out_path.name}",
            )

            if out_path.exists():
                if overwrite:
                    out_path.unlink()
                else:
                    out_path = unique_output_path(out_path)

            command = [mkvmerge, "-o", str(out_path)]
            for input_spec in inputs:
                command.extend(
                    self._build_input_args(
                        Path(input_spec["path"]),
                        input_spec["tracks"],
                    )
                )

            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

            output_lines = []
            assert process.stdout is not None
            for line in process.stdout:
                line = line.rstrip()
                output_lines.append(line)

                match = re.search(r"Progress:\s*(\d+)%", line, flags=re.IGNORECASE)
                if match:
                    percent = int(match.group(1))
                    js_progress(
                        index - 1,
                        len(jobs),
                        f"{index}/{len(jobs)} — {out_path.name} — {percent}%",
                    )

            return_code = process.wait()
            if return_code != 0:
                details = "\n".join(output_lines[-25:])
                raise RuntimeError(
                    f"mkvmerge exited with code {return_code} for file "
                    f"{out_path.name}.\n\n{details}"
                )

            results.append(str(out_path))
            js_progress(
                index,
                len(jobs),
                f"Done: {out_path.name}",
            )

        js_status(f"Finished. Created {len(results)} file(s).", "success")
        return {"ok": True, "outputs": results}

    def _build_pair_jobs(
        self, items_a, items_b, out_dir: Path, overwrite: bool, tracks_a, tracks_b
    ):
        def index_by_number(items, label):
            mapping = {}
            for item in items:
                number = str(item.get("number", "")).strip()
                if not number:
                    raise RuntimeError(f"{label}: a selected file has no number.")
                if number in mapping:
                    raise RuntimeError(
                        f"{label}: number '{number}' appears more than once among the selected files."
                    )
                mapping[number] = item
            return mapping

        a = index_by_number(items_a, "Folder A")
        b = index_by_number(items_b, "Folder B")

        common = sorted(set(a) & set(b), key=natural_key)
        if not common:
            raise RuntimeError(
                "There are no matching numbers between the selected files in Folder A and Folder B."
            )

        missing_a = sorted(set(b) - set(a), key=natural_key)
        missing_b = sorted(set(a) - set(b), key=natural_key)

        if missing_a or missing_b:
            parts = []
            if missing_a:
                parts.append("only in B: " + ", ".join(missing_a))
            if missing_b:
                parts.append("only in A: " + ", ".join(missing_b))
            js_status(
                "Skipped numbers without a matching pair (" + "; ".join(parts) + ").",
                "warning",
            )

        jobs = []
        for number in common:
            path_a = Path(a[number]["path"])
            path_b = Path(b[number]["path"])

            # The output name is based on the Folder A file for immediate readability.
            base_name = sanitize_filename(path_a.stem + "_muxed") + ".mkv"
            output = out_dir / base_name

            jobs.append(
                {
                    "number": number,
                    "inputs": [
                        {"path": path_a, "tracks": tracks_a},
                        {"path": path_b, "tracks": tracks_b},
                    ],
                    "output": output,
                }
            )
        return jobs

    def _build_single_job(
        self,
        items_a,
        items_b,
        out_dir: Path,
        requested_name: str,
        overwrite: bool,
        tracks_a,
        tracks_b,
    ):
        inputs = [
            {"path": Path(item["path"]), "tracks": tracks_a}
            for item in items_a
        ]
        inputs.extend(
            {"path": Path(item["path"]), "tracks": tracks_b}
            for item in items_b
        )
        if len(inputs) < 2:
            raise RuntimeError(
                "The 'single MKV' mode requires at least two selected files."
            )

        name = sanitize_filename(Path(requested_name).stem) + ".mkv"
        return [{"inputs": inputs, "output": out_dir / name}]


HTML = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MKV Pair Muxer</title>
<style>
    :root {
        color-scheme: dark;
        --bg: #101215;
        --panel: #181b20;
        --panel2: #20242a;
        --border: #303741;
        --text: #f1f3f5;
        --muted: #9aa4b2;
        --accent: #6aa9ff;
        --danger: #ff6b6b;
        --ok: #75d69c;
        --warn: #f6c96b;
    }
    * { box-sizing: border-box; }
    body {
        margin: 0;
        background: var(--bg);
        color: var(--text);
        font-family: Inter, Segoe UI, Arial, sans-serif;
        font-size: 14px;
    }
    .app { padding: 18px; max-width: 1500px; margin: 0 auto; }
    h1 { margin: 0 0 4px; font-size: 22px; }
    .subtitle { color: var(--muted); margin-bottom: 16px; }
    .toolbar {
        display: grid;
        grid-template-columns: 1fr 1fr;
        gap: 12px;
        margin-bottom: 14px;
    }
    .panel {
        background: var(--panel);
        border: 1px solid var(--border);
        border-radius: 10px;
        overflow: hidden;
    }
    .panel-head {
        padding: 12px;
        display: flex;
        gap: 8px;
        align-items: center;
        border-bottom: 1px solid var(--border);
    }
    .panel-title { font-weight: 700; margin-right: auto; }
    button {
        border: 1px solid var(--border);
        background: var(--panel2);
        color: var(--text);
        border-radius: 7px;
        padding: 8px 11px;
        cursor: pointer;
    }
    button:hover { border-color: var(--accent); }
    button.primary {
        background: var(--accent);
        color: #07131f;
        border-color: var(--accent);
        font-weight: 800;
    }
    button:disabled { opacity: .5; cursor: default; }
    .folder-path {
        color: var(--muted);
        padding: 0 12px 10px;
        overflow: hidden;
        white-space: nowrap;
        text-overflow: ellipsis;
    }
    .track-config {
        border-top: 1px solid var(--border);
        border-bottom: 1px solid var(--border);
        padding: 10px 12px;
        background: #14171b;
    }
    .track-config-head {
        display: flex;
        align-items: center;
        gap: 6px;
        flex-wrap: wrap;
        margin-bottom: 8px;
    }
    .track-config-title {
        font-weight: 700;
        margin-right: auto;
    }
    .track-config button {
        padding: 5px 8px;
        font-size: 12px;
    }
    .track-hint {
        color: var(--muted);
        font-size: 11px;
        margin-bottom: 7px;
    }
    .track-list {
        max-height: 145px;
        overflow: auto;
        border: 1px solid #282e36;
        border-radius: 7px;
        background: #101318;
    }
    .track-row {
        display: grid;
        grid-template-columns: 28px 46px 82px minmax(80px, 1fr);
        gap: 7px;
        align-items: center;
        padding: 6px 7px;
        border-bottom: 1px solid #252a31;
    }
    .track-row:last-child { border-bottom: 0; }
    .track-id {
        font-family: Consolas, monospace;
        color: var(--accent);
        font-weight: 700;
    }
    .track-type {
        text-transform: uppercase;
        font-size: 11px;
        color: #d7deea;
        font-weight: 700;
    }
    .track-meta {
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        color: var(--muted);
        font-size: 12px;
    }
    .track-empty {
        padding: 9px;
        color: var(--muted);
        font-size: 12px;
    }
    .table-wrap {
        height: 300px;
        overflow: auto;
    }
    table {
        width: 100%;
        border-collapse: collapse;
    }
    th, td {
        border-bottom: 1px solid #262c33;
        padding: 7px 8px;
        text-align: left;
        vertical-align: middle;
    }
    th {
        position: sticky;
        top: 0;
        background: #1b1f24;
        z-index: 2;
        color: var(--muted);
        font-size: 12px;
    }
    td.name {
        max-width: 420px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }
    input[type="number"], input[type="text"], select {
        background: #111419;
        color: var(--text);
        border: 1px solid var(--border);
        border-radius: 6px;
        padding: 7px 8px;
    }
    input[type="number"] { width: 80px; }
    .bottom {
        margin-top: 14px;
        background: var(--panel);
        border: 1px solid var(--border);
        border-radius: 10px;
        padding: 14px;
    }
    .row {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 10px;
        margin-bottom: 10px;
    }
    .grow { flex: 1; min-width: 250px; }
    .grow input { width: 100%; }
    .status {
        margin-top: 10px;
        min-height: 22px;
        color: var(--muted);
        white-space: pre-wrap;
    }
    .status.success { color: var(--ok); }
    .status.error { color: var(--danger); }
    .status.warning { color: var(--warn); }
    progress { width: 100%; height: 18px; }
    .small { color: var(--muted); font-size: 12px; }
    .mkvmerge { font-family: Consolas, monospace; color: var(--muted); }
</style>
</head>
<body>
<div class="app">
    <h1>MKV Pair Muxer</h1>
    <div class="subtitle">
        Pair MKV files by custom numbers and mux them without re-encoding using MKVToolNix.
    </div>

    <div class="toolbar">
        <div class="panel">
            <div class="panel-head">
                <div class="panel-title">Folder A</div>
                <button onclick="chooseFolder('a')">Select folder</button>
                <button onclick="toggleAll('a', true)">Select all</button>
                <button onclick="toggleAll('a', false)">Deselect all</button>
            </div>
            <div class="folder-path" id="path-a">No folder selected</div>
            <div class="track-config">
                <div class="track-config-head">
                    <div class="track-config-title">Tracks from Folder A</div>
                    <button onclick="selectTrackPreset('a', 'all')">All tracks</button>
                    <button onclick="selectTrackPreset('a', 'av')">Video + audio</button>
                    <button onclick="selectTrackPreset('a', 'video')">Video only</button>
                    <button onclick="selectTrackPreset('a', 'audio')">Audio only</button>
                    <button onclick="refreshTracks('a')">Refresh</button>
                </div>
                <div class="track-hint">Tracks are read from the first MKV. The same ID selection is applied to every file in this folder.</div>
                <div class="track-list" id="tracks-a"><div class="track-empty">Select folder.</div></div>
            </div>
            <div class="table-wrap">
                <table>
                    <thead>
                        <tr>
                            <th style="width:50px">Use</th>
                            <th style="width:90px">Number</th>
                            <th>File</th>
                            <th style="width:95px">Size</th>
                        </tr>
                    </thead>
                    <tbody id="list-a"></tbody>
                </table>
            </div>
        </div>

        <div class="panel">
            <div class="panel-head">
                <div class="panel-title">Folder B</div>
                <button onclick="chooseFolder('b')">Select folder</button>
                <button onclick="toggleAll('b', true)">Select all</button>
                <button onclick="toggleAll('b', false)">Deselect all</button>
            </div>
            <div class="folder-path" id="path-b">No folder selected</div>
            <div class="track-config">
                <div class="track-config-head">
                    <div class="track-config-title">Tracks from Folder B</div>
                    <button onclick="selectTrackPreset('b', 'all')">All tracks</button>
                    <button onclick="selectTrackPreset('b', 'av')">Video + audio</button>
                    <button onclick="selectTrackPreset('b', 'video')">Video only</button>
                    <button onclick="selectTrackPreset('b', 'audio')">Audio only</button>
                    <button onclick="refreshTracks('b')">Refresh</button>
                </div>
                <div class="track-hint">Tracks are read from the first MKV. The same ID selection is applied to every file in this folder.</div>
                <div class="track-list" id="tracks-b"><div class="track-empty">Select folder.</div></div>
            </div>
            <div class="table-wrap">
                <table>
                    <thead>
                        <tr>
                            <th style="width:50px">Use</th>
                            <th style="width:90px">Number</th>
                            <th>File</th>
                            <th style="width:95px">Size</th>
                        </tr>
                    </thead>
                    <tbody id="list-b"></tbody>
                </table>
            </div>
        </div>
    </div>

    <div class="bottom">
        <div class="row">
            <label>Mode:</label>
            <select id="mode" onchange="modeChanged()">
                <option value="pair">Pair by number — separate output for each pair</option>
                <option value="single">All selected files — one MKV container</option>
            </select>

            <label>
                <input id="overwrite" type="checkbox">
                Overwrite existing outputs
            </label>
        </div>

        <div class="row">
            <button onclick="chooseOutput()">Output folder</button>
            <div class="grow">
                <input id="output-folder" type="text" placeholder="Output folder">
            </div>
        </div>

        <div class="row" id="single-name-row" style="display:none">
            <label>Single output filename:</label>
            <div class="grow">
                <input id="single-name" type="text" value="merged.mkv">
            </div>
        </div>

        <div class="row">
            <button onclick="chooseMkvmerge()">Select mkvmerge</button>
            <button onclick="testMkvmerge()">Test mkvmerge</button>
            <div class="mkvmerge grow" id="mkvmerge-path">searching...</div>
            <button class="primary" id="start-button" onclick="startMux()">START</button>
        </div>

        <div class="small">
            A file from Folder A and a file from Folder B with the same number form one pair.
            For each folder, choose the exact track IDs independently. Example: A = VIDEO ID 0 + AUDIO ID 1, B = AUDIO ID 1 only.
        </div>

        <div style="margin-top:12px">
            <progress id="progress" max="1" value="0"></progress>
            <div class="status" id="status">Ready.</div>
        </div>
    </div>
</div>

<script>
const state = {
    a: [],
    b: [],
    tracks: { a: [], b: [] }
};

function escapeHtml(text) {
    return String(text)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;");
}

function humanSize(bytes) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let n = Number(bytes || 0);
    let i = 0;
    while (n >= 1024 && i < units.length - 1) {
        n /= 1024;
        i++;
    }
    return `${n.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function trackTypeLabel(type) {
    const labels = {
        video: "VIDEO",
        audio: "AUDIO",
        subtitles: "SUBTITLES",
        buttons: "BUTTONS"
    };
    return labels[type] || String(type || "OTHER").toUpperCase();
}

function renderTracks(side) {
    const el = document.getElementById(`tracks-${side}`);
    const tracks = state.tracks[side] || [];

    if (!tracks.length) {
        el.innerHTML = `<div class="track-empty">No tracks were detected.</div>`;
        return;
    }

    el.innerHTML = tracks.map((track, index) => {
        const meta = [
            track.codec,
            track.language ? `language: ${track.language}` : "",
            track.name ? `name: ${track.name}` : "",
            track.details || "",
            track.default ? "default" : "",
            track.forced ? "forced" : ""
        ].filter(Boolean).join(" • ");

        return `
            <div class="track-row">
                <div><input type="checkbox" ${track.selected ? "checked" : ""}
                    onchange="setTrackSelected('${side}', ${index}, this.checked)"></div>
                <div class="track-id">ID ${escapeHtml(track.id)}</div>
                <div class="track-type">${escapeHtml(trackTypeLabel(track.type))}</div>
                <div class="track-meta" title="${escapeHtml(meta)}">${escapeHtml(meta || "—")}</div>
            </div>
        `;
    }).join("");
}

function setTrackSelected(side, index, checked) {
    state.tracks[side][index].selected = checked;
}

function selectTrackPreset(side, preset) {
    const tracks = state.tracks[side] || [];
    tracks.forEach(track => {
        if (preset === "all") track.selected = true;
        else if (preset === "av") track.selected = ["video", "audio"].includes(track.type);
        else if (preset === "video") track.selected = track.type === "video";
        else if (preset === "audio") track.selected = track.type === "audio";
    });
    renderTracks(side);
}

async function refreshTracks(side) {
    const result = await pywebview.api.probe_folder_tracks(side);
    if (!result || !result.ok) {
        setStatus((result && result.error) || "Failed to read tracks.", "error");
        return;
    }
    state.tracks[side] = result.tracks || [];
    renderTracks(side);
    setStatus(`Tracks read from: ${result.sample}`, "success");
}

function render(side) {
    const tbody = document.getElementById(`list-${side}`);
    const items = state[side];
    tbody.innerHTML = items.map((item, index) => `
        <tr>
            <td>
                <input
                    type="checkbox"
                    ${item.selected ? "checked" : ""}
                    onchange="setSelected('${side}', ${index}, this.checked)"
                >
            </td>
            <td>
                <input
                    type="number"
                    min="0"
                    step="1"
                    value="${escapeHtml(item.number)}"
                    onchange="setNumber('${side}', ${index}, this.value)"
                >
            </td>
            <td class="name" title="${escapeHtml(item.path)}">${escapeHtml(item.name)}</td>
            <td>${humanSize(item.size)}</td>
        </tr>
    `).join("");
}

function setSelected(side, index, checked) {
    state[side][index].selected = checked;
}

function setNumber(side, index, value) {
    state[side][index].number = String(value).trim();
}

function toggleAll(side, value) {
    state[side].forEach(x => x.selected = value);
    render(side);
}

async function chooseFolder(side) {
    const result = await pywebview.api.choose_folder(side);
    if (!result || result.cancelled) return;

    state[side] = result.files || [];
    state.tracks[side] = result.tracks || [];
    document.getElementById(`path-${side}`).textContent = result.folder;
    if (result.outputFolder) {
        document.getElementById("output-folder").value = result.outputFolder;
    }
    render(side);
    renderTracks(side);
    updatePairStatus();
    if (result.trackError) {
        setStatus(`Files loaded, but track detection failed: ${result.trackError}`, "warning");
    }
}

async function chooseOutput() {
    const result = await pywebview.api.choose_folder("output");
    if (!result || result.cancelled) return;
    document.getElementById("output-folder").value = result.folder;
}

async function chooseMkvmerge() {
    const result = await pywebview.api.choose_mkvmerge();
    if (!result || result.cancelled) return;

    if (result.error) {
        setStatus(result.error, "error");
        return;
    }

    document.getElementById("mkvmerge-path").textContent = result.path || "none";
    setStatus("mkvmerge path set.", "success");
}

async function testMkvmerge() {
    const result = await pywebview.api.test_mkvmerge();
    if (result.path) {
        document.getElementById("mkvmerge-path").textContent = result.path;
    }
    setStatus(result.message, result.ok ? "success" : "error");
}

function modeChanged() {
    const single = document.getElementById("mode").value === "single";
    document.getElementById("single-name-row").style.display = single ? "flex" : "none";
}

function collect(side) {
    return state[side].map(item => ({
        name: item.name,
        path: item.path,
        size: item.size,
        number: String(item.number).trim(),
        selected: !!item.selected
    }));
}

function collectTracks(side) {
    return (state.tracks[side] || []).map(track => ({
        id: Number(track.id),
        type: track.type,
        codec: track.codec || "",
        language: track.language || "",
        name: track.name || "",
        selected: !!track.selected
    }));
}

function updatePairStatus() {
    const aCount = state.a.length;
    const bCount = state.b.length;
    if (aCount || bCount) {
        setStatus(`Loaded: Folder A = ${aCount} MKV, Folder B = ${bCount} MKV.`, "info");
    }
}

async function startMux() {
    const btn = document.getElementById("start-button");
    btn.disabled = true;

    try {
        const payload = {
            mode: document.getElementById("mode").value,
            overwrite: document.getElementById("overwrite").checked,
            outputFolder: document.getElementById("output-folder").value.trim(),
            singleName: document.getElementById("single-name").value.trim(),
            itemsA: collect("a"),
            itemsB: collect("b"),
            tracksA: collectTracks("a"),
            tracksB: collectTracks("b")
        };

        const result = await pywebview.api.start_mux(payload);
        if (!result.ok) {
            setStatus(result.error || "Unknown error.", "error");
            return;
        }

        setStatus(
            `Ready.\n${result.outputs.join("\n")}`,
            "success"
        );
    } catch (err) {
        setStatus(String(err), "error");
    } finally {
        btn.disabled = false;
    }
}

window.setStatus = function(message, kind="info") {
    const el = document.getElementById("status");
    el.textContent = message;
    el.className = `status ${kind}`;
};

window.setProgress = function(done, total, message) {
    const p = document.getElementById("progress");
    p.max = Math.max(1, Number(total));
    p.value = Number(done);
    if (message) setStatus(message, "info");
};

window.addEventListener("pywebviewready", async () => {
    const data = await pywebview.api.get_state();
    document.getElementById("mkvmerge-path").textContent =
        data.mkvmerge || "not found automatically";

    if (data.outputFolder) {
        document.getElementById("output-folder").value = data.outputFolder;
    }
});
</script>
</body>
</html>
"""


def main():
    global WINDOW

    api = Api()
    WINDOW = webview.create_window(
        APP_TITLE,
        html=HTML,
        js_api=api,
        width=1360,
        height=850,
        min_size=(950, 650),
    )

    webview.start(debug=False)


if __name__ == "__main__":
    main()
