from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import deque
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from typing import Any

import webview


APP_TITLE = "MKV Pair Muxer"
INPUT_EXTENSIONS = {".mkv", ".mp4"}
WINDOW = None
DEFAULT_QUICK_LANGUAGE = "pol"
# ISO 639-2 codes (bibliographic variants where applicable).
LANGUAGE_CODES = frozenset((
    "aar abk ace ach ada ady afa afh afr ain aka akk alb ale alg alt amh ang anp apa "
    "ara arc arg arm arn arp art arw asm ast ath aus ava ave awa aym aze bad bai bak "
    "bal bam ban baq bas bat bej bel bem ben ber bho bih bik bin bis bla bnt bos bra "
    "bre btk bua bug bul bur byn cad cai car cat cau ceb cel cha chb che chg chi chk "
    "chm chn cho chp chr chu chv chy cmc cnr cop cor cos cpe cpf cpp cre crh crp csb "
    "cus cze dak dan dar day del den dgr din div doi dra dsb dua dum dut dyu dzo efi "
    "egy eka elx eng enm epo est ewe ewo fan fao fat fij fil fin fiu fon fre frm fro "
    "frr frs fry ful fur gaa gay gba gem geo ger gez gil gla gle glg glv gmh goh gon "
    "gor got grb grc gre grn gsw guj gwi hai hat hau haw heb her hil him hin hit hmn "
    "hmo hrv hsb hun hup iba ibo ice ido iii ijo iku ile ilo ina inc ind ine inh ipk "
    "ira iro ita jav jbo jpn jpr jrb kaa kab kac kal kam kan kar kas kau kaw kaz kbd "
    "kha khi khm kho kik kin kir kmb kok kom kon kor kos kpe krc krl kro kru kua kum "
    "kur kut lad lah lam lao lat lav lez lim lin lit lol loz ltz lua lub lug lui lun "
    "luo lus mac mad mag mah mai mak mal man mao map mar mas may mdf mdr men mga mic "
    "min mkh mlg mlt mnc mni mno moh mon mos mun mus mwl mwr myn myv nah nai nap nau "
    "nav nbl nde ndo nds nep new nia nic niu nno nob nog non nor nqo nso nub nwc nya "
    "nym nyn nyo nzi oci oji ori orm osa oss ota oto paa pag pal pam pan pap pau peo "
    "per phi phn pli pol pon por pra pro pus que raj rap rar roa roh rom rum run rup "
    "rus sad sag sah sai sal sam san sas sat scn sco sel sem sga sgn shn sid sin sio "
    "sit sla slo slv sma sme smi smj smn smo sms sna snd snk sog som son sot spa srd "
    "srn srp srr ssa ssw suk sun sus sux swa swe syc syr tah tai tam tat tel tem ter "
    "tet tgk tgl tha tib tig tir tiv tkl tlh tli tmh tog ton tpi tsi tsn tso tuk tum "
    "tup tur tut tvl twi tyv udm uga uig ukr umb urd uzb vai ven vie vol vot wak wal "
    "war was wel wen wln wol xal xho yao yap yid yor ypk zap zbl zen zgh zha znd zul "
    "zun zza "
).split())


def settings_path() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / APP_TITLE / "settings.json"


def validate_language(value: Any) -> str:
    code = str(value).strip().lower()
    if code not in LANGUAGE_CODES:
        raise ValueError(f"Unsupported language code: {code}")
    return code


def read_settings() -> dict[str, Any]:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_settings(data: dict[str, Any]) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Replace atomically so an interrupted save cannot leave a partial JSON file.
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix="settings-", suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump(data, temp, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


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


def output_candidates(requested: Path):
    yield requested
    for number in count(2):
        yield requested.with_name(f"{requested.stem} ({number}){requested.suffix}")


def plan_outputs(jobs, payload, overwrite: bool) -> set[str]:
    # Protect the entire file list, including unchecked rows and the hidden Solo side.
    reserved = set()
    source_ids = set()
    for side in ("itemsA", "itemsB"):
        for item in payload.get(side, []):
            if not item.get("path"):
                continue
            source = Path(item["path"])
            reserved.add(str(source.absolute()).casefold())
            try:
                reserved.add(str(source.resolve()).casefold())
                info = source.stat()
            except FileNotFoundError:
                continue  # Missing selected inputs are reported by their own jobs.
            except (OSError, RuntimeError) as exc:
                # The file might alias an existing output that we cannot identify.
                if overwrite:
                    js_log(f"Cannot verify {source}. Using new names for this batch. {exc}")
                    overwrite = False
                continue
            source_ids.add((info.st_dev, info.st_ino))

    for job in jobs:
        requested = job["output"]
        for candidate in output_candidates(requested):
            key = str(candidate).casefold()
            if key in reserved:
                continue
            try:
                previous = candidate.lstat()
            except FileNotFoundError:
                previous = None
            except OSError as exc:
                job["planning_error"] = str(exc)
                reserved.add(key)
                break
            else:
                # A generated suffix must always be free, even in overwrite mode.
                if (not overwrite or candidate != requested or not stat.S_ISREG(previous.st_mode)
                        or (previous.st_dev, previous.st_ino) in source_ids):
                    continue

            reserved.add(key)
            job["output"] = candidate
            job["previous"] = previous
            if candidate != requested:
                js_log(f"Name already in use: {requested.name} -> {candidate.name}")
            break
    return reserved


@contextmanager
def staged_output(destination: Path):
    # Use the same filesystem for atomic publication. Close the handle for Windows.
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=".mux-", suffix=".tmp", delete=False
    ) as temp:
        staged = Path(temp.name)
    try:
        yield staged
    finally:
        staged.unlink(missing_ok=True)


def publish_output(staged: Path, destination: Path, previous: os.stat_result | None,
                   reserved: set[str], *, warning: bool) -> Path:
    info = staged.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise RuntimeError(f"mkvmerge produced no data for {destination.name}.")

    if previous is not None and not warning:
        current = destination.lstat()
        if (not os.path.samestat(previous, current)
                or previous.st_mtime_ns != current.st_mtime_ns
                or previous.st_size != current.st_size):
            raise RuntimeError(f"Output changed during muxing: {destination}. Please retry.")
        os.replace(staged, destination)
        return destination

    # A warning may use a free name, but never replace an existing file.
    for candidate in output_candidates(destination):
        key = str(candidate).casefold()
        if candidate == destination:
            if previous is not None:
                continue
        elif key in reserved or os.path.lexists(candidate):
            continue
        try:
            if os.name == "nt":
                os.rename(staged, candidate)
            else:
                os.link(staged, candidate)
        except FileExistsError:
            if not warning:
                raise
            continue  # Another writer claimed this name. Try the next number.
        reserved.add(key)
        return candidate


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


def js_log(message: str):
    if WINDOW is not None:
        try:
            WINDOW.evaluate_js(f"window.appendLog({json.dumps(message)});")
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
        self.settings = read_settings()
        try:
            self.quick_language = validate_language(self.settings.get("quickLanguage", DEFAULT_QUICK_LANGUAGE))
        except ValueError:
            self.quick_language = DEFAULT_QUICK_LANGUAGE

    def set_quick_language(self, value: str):
        try:
            code = validate_language(value)
            settings = {**self.settings, "quickLanguage": code}
            write_settings(settings)
            self.settings = settings
            self.quick_language = code
            return {"ok": True, "quickLanguage": code}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def toggle_fullscreen(self):
        WINDOW.toggle_fullscreen()

    def get_state(self):
        return {
            "folderA": self.folder_a,
            "folderB": self.folder_b,
            "outputFolder": self.output_folder,
            "mkvmerge": self.mkvmerge_path,
            "quickLanguage": self.quick_language,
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
        probe = self._probe_sample(files) if files else {}

        return {
            "cancelled": False,
            "folder": folder,
            "files": files,
            "tracks": probe.get("tracks", []),
            "sample": probe.get("sample"),
            "trackError": probe.get("error"),
            "outputFolder": self.output_folder,
        }

    def scan_folder(self, folder: str):
        root = Path(folder)
        if not root.is_dir():
            return []

        files = sorted(
            (p for p in root.iterdir() if p.is_file() and p.suffix.lower() in INPUT_EXTENSIONS),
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
                (result.stderr or result.stdout or "Failed to read media tracks.").strip()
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
            return {"ok": False, "error": "There are no MKV or MP4 files in this folder."}

        return self._probe_sample(files)

    def _probe_sample(self, files):
        first_error = None
        for item in files:
            try:
                tracks = self.probe_tracks(item["path"])
                if tracks:
                    return {"ok": True, "tracks": tracks, "sample": item["name"]}
                first_error = first_error or f"No tracks found in {item['name']}."
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                first_error = first_error or str(exc)
                if not self.mkvmerge_path:
                    break
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": first_error or "No readable tracks found."}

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

        # Per-input, per-track override. Do not copy the sample file's original
        # language to every episode; leave unedited tracks entirely untouched.
        for track in selected:
            override = track.get("languageOverride")
            if override:
                code = validate_language(override)
                args += ["--language", f"{int(track['id'])}:{code}"]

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

        out_dir = Path(output_folder).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        mode = payload.get("mode", "pair")
        overwrite = bool(payload.get("overwrite", False))
        items_a = [x for x in payload.get("itemsA", []) if x.get("selected")]
        items_b = [x for x in payload.get("itemsB", []) if x.get("selected")]
        if mode == "solo":
            side = payload.get("soloSide", "a")
            if side not in ("a", "b"):
                raise RuntimeError("Unknown Solo source.")
            if side == "a":
                items_b = []
            else:
                items_a = []
        tracks_a = payload.get("tracksA", [])
        tracks_b = payload.get("tracksB", [])

        if items_a and not any(t.get("selected") for t in tracks_a):
            raise RuntimeError("Folder A: select at least one track (video/audio/subtitles).")
        if items_b and not any(t.get("selected") for t in tracks_b):
            raise RuntimeError("Folder B: select at least one track (video/audio/subtitles).")

        unpaired = []
        if mode == "pair":
            jobs, unpaired = self._build_pair_jobs(
                items_a, items_b, out_dir, overwrite, tracks_a, tracks_b
            )
        elif mode == "solo":
            jobs = self._build_solo_jobs(items_a, items_b, out_dir, tracks_a, tracks_b)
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

        reserved = plan_outputs(jobs, payload, overwrite)
        total = len(jobs)
        js_status(f"Started. Number of jobs: {total}", "info")
        outputs, errors, warning_details = [], [], []

        for index, job in enumerate(jobs, start=1):
            target = job["output"]
            sources = [str(item["path"]) for item in job["inputs"]]
            js_progress(index - 1, total, f"{index}/{total} — {target.name}")
            js_log(f"\n--- {index}/{total}: {target} ---")
            try:
                output, warning = self._mux_job(mkvmerge, job, reserved, index, total)
            except Exception as exc:
                # A failed job must not discard completed results or stop the queue.
                message = str(exc) or type(exc).__name__
                errors.append({"inputs": sources, "output": str(target), "message": message})
                js_log(f"[error] {', '.join(sources)}\n{message}")
            else:
                outputs.append(str(output))
                if warning:
                    warning_details.append({
                        "inputs": sources, "output": str(output), "message": warning
                    })
                    js_log(f"Completed with warnings. Saved as: {output}")
                else:
                    js_log(f"Saved as: {output}")
            js_progress(index, total, "")

        warnings = [item["output"] for item in warning_details]
        summary = (
            f"Zakończono kolejkę. Bez uwag: {len(outputs) - len(warnings)}"
            f"  •  Ostrzeżenia: {len(warnings)}  •  Błędy: {len(errors)}"
        )
        if unpaired:
            summary += f"  •  Bez pary: {len(unpaired)}"
        return {
            "unpaired": unpaired,
            "ok": not errors,
            "summary": summary,
            "error": summary if errors else None,
            "outputs": outputs,
            "warnings": warnings,
            "warningDetails": warning_details,
            "errors": errors,
        }

    def _mux_job(self, mkvmerge, job, reserved, index, total):
        target = job["output"]
        if "planning_error" in job:
            raise RuntimeError(job["planning_error"])

        args = []
        for item in job["inputs"]:
            path = item["path"]
            if not path.is_file():
                raise RuntimeError(f"Nie znaleziono pliku wejściowego: {path}")
            args.extend(self._build_input_args(path, item["tracks"]))

        with staged_output(target) as staged:
            command = [mkvmerge, "--gui-mode", "-o", str(staged), *args]
            diagnostics = {"error": [], "warning": []}
            tail = deque(maxlen=25)
            with subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            ) as process:
                assert process.stdout is not None
                for line in process.stdout:
                    line = line.rstrip()
                    js_log(line)
                    progress = re.match(r"(?:#GUI#progress|Progress:|Postęp:)\s*(\d+)%", line, re.I)
                    if progress:
                        js_progress(index - 1, total, f"{index}/{total} — {target.name} — {progress[1]}%")
                        continue
                    if line:
                        tail.append(line)
                    # GUI markers identify diagnostics independently of the UI language.
                    for kind in diagnostics:
                        prefix = f"#GUI#{kind} "
                        if line.startswith(prefix):
                            diagnostics[kind].append(line[len(prefix):])
                code = process.wait()

            if code not in (0, 1):
                details = "\n".join(diagnostics["error"] or tail)
                raise RuntimeError(f"mkvmerge (kod {code})\n{details}".strip())

            output = publish_output(staged, target, job["previous"], reserved, warning=code == 1)
        warning = ""
        if code == 1:
            warning = "\n".join(diagnostics["warning"] or tail) or "mkvmerge (kod 1)"
        return output, warning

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

        unpaired = [
            str(mapping[number]["path"])
            for mapping, other in ((a, b), (b, a))
            for number in sorted(mapping.keys() - other.keys(), key=natural_key)
        ]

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
        return jobs, unpaired

    def _build_solo_jobs(self, items_a, items_b, out_dir, tracks_a, tracks_b):
        jobs = []
        for items, tracks in ((items_a, tracks_a), (items_b, tracks_b)):
            for item in items:
                path = Path(item["path"])
                jobs.append({
                    "inputs": [{"path": path, "tracks": tracks}],
                    "output": out_dir / (sanitize_filename(path.stem + "_muxed") + ".mkv"),
                })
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
    .app {
        padding: 18px;
        height: 100vh;
        min-height: 760px;
        display: flex;
        flex-direction: column;
    }
    .heading { display: flex; align-items: center; gap: 12px; }
    .heading h1 { margin-right: auto; }
    .toolbar > .panel { min-width: 0; display: flex; flex-direction: column; }
    .panel-head { flex-wrap: wrap; }
    .table-wrap { flex: 1; min-height: 100px; }
    .bottom { flex-shrink: 0; }
    .mkvmerge { overflow-wrap: anywhere; }
    select { max-width: 100%; }
    .status { max-height: 100px; overflow: auto; overflow-wrap: anywhere; }
    .toolbar.solo { grid-template-columns: minmax(0, 1fr); }
    .panel[hidden] { display: none; }
    h1 { margin: 0 0 4px; font-size: 22px; }
    .subtitle { color: var(--muted); margin-bottom: 16px; }
    .toolbar {
        display: grid;
        grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
        flex: 1;
        min-height: 340px;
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
        flex-shrink: 0;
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
        max-height: clamp(145px, 20vh, 320px);
        overflow: auto;
        border: 1px solid #282e36;
        border-radius: 7px;
        background: #101318;
    }
    .track-splitter {
        flex: 0 0 14px;
        width: 100%;
        padding: 0;
        border: 0;
        border-radius: 0;
        background: #20242a;
        cursor: row-resize;
        touch-action: none;
        display: flex;
        align-items: center;
        justify-content: center;
    }
    .track-splitter::after {
        content: "";
        width: 52px;
        height: 4px;
        border-radius: 3px;
        background: var(--muted);
    }
    .track-splitter:hover::after, .track-splitter:focus-visible::after {
        background: var(--accent);
    }
    body.resizing { cursor: row-resize; user-select: none; }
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
    .track-actions { display: flex; align-items: center; gap: 4px; min-width: 0; }
    .track-actions .track-meta { flex: 1; min-width: 0; }
    .track-actions .lang-quick {
        flex-shrink: 0; padding: 3px 7px; color: var(--accent);
        border-color: #3c526f; font-size: 11px; white-space: nowrap;
    }
    .track-actions .lang-quick.applied { color: var(--ok); border-color: #3b6650; }
    .settings-button { font-size: 18px; line-height: 20px; padding: 7px 10px; }
    #language-settings {
        width: min(440px, 90vw); padding: 20px; background: var(--panel);
        color: var(--text); border: 1px solid var(--border); border-radius: 12px;
    }
    #language-settings::backdrop { background: rgba(0,0,0,.65); }
    #language-settings h2 { font-size: 18px; margin: 0 0 14px; }
    #language-settings select { width: 100%; margin: 8px 0 12px; }
    #language-settings .row { justify-content: flex-end; margin: 16px 0 0; }
    #language-settings-error { color: var(--danger); overflow-wrap: anywhere; }
    .track-empty {
        padding: 9px;
        color: var(--muted);
        font-size: 12px;
    }
    .table-wrap {
        height: auto;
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
    .status, #mux-log { user-select: text; -webkit-user-select: text; }
    #mux-log {
        width: 100%; height: 130px; resize: vertical;
        background: #101318; color: var(--text);
        border: 1px solid var(--border); border-radius: 6px;
        padding: 8px; font: 12px Consolas, monospace;
    }
    #batch-report {
        width: min(940px, 94vw);
        max-height: 88vh;
        padding: 0;
        color: var(--text);
        background: var(--panel);
        border: 1px solid var(--border);
        border-radius: 12px;
        user-select: text;
    }
    #batch-report[open] { display: flex; flex-direction: column; }
    #batch-report::backdrop { background: rgba(0,0,0,.65); }
    #batch-report header { padding: 20px; }
    #batch-report h2 { margin: 0 0 8px; font-size: 19px; }
    #report-counts { color: var(--muted); }
    #report-list { padding: 0 20px; overflow: auto; overflow-wrap: anywhere; }
    #report-list section { margin-bottom: 18px; }
    #report-list h3 { margin: 0 0 6px; font-size: 15px; }
    #report-list .errors h3 { color: var(--danger); }
    #report-list .warnings h3, #report-list .unpaired h3 { color: var(--warn); }
    #report-list .saved h3 { color: var(--ok); }
    #report-list details, #report-list .file { padding: 9px 0; border-top: 1px solid var(--border); }
    #report-list summary { cursor: pointer; font-weight: 600; }
    #report-list .paths, #report-list .reason { margin-top: 6px; white-space: pre-wrap; line-height: 1.45; }
    #report-list .paths { color: var(--muted); font-size: 13px; }
    #batch-report footer {
        display: flex; align-items: center; gap: 12px;
        border-top: 1px solid var(--border); padding: 14px 20px;
    }
    #report-copy-status { margin-right: auto; }
    .status.success { color: var(--ok); }
    .status.error { color: var(--danger); }
    .status.warning { color: var(--warn); }
    progress { width: 100%; height: 18px; }
    .small { color: var(--muted); font-size: 12px; }
    .mkvmerge { font-family: Consolas, monospace; color: var(--muted); }
    @media (max-width: 1050px) {
        .app { height: auto; min-height: 100vh; }
        .toolbar { grid-template-columns: minmax(0, 1fr); flex: none; }
        .toolbar > .panel { height: 520px; }
    }
</style>
</head>
<body>
<div class="app">
    <div class="heading">
        <h1>MKV Pair Muxer</h1>
        <button class="settings-button" id="settings-button" onclick="openLanguageSettings()"
            title="Quick language settings" aria-label="Quick language settings">&#9881;</button>
        <button onclick="toggleFullscreen()">Full screen (F11)</button>
    </div>
    <div class="subtitle">
        Select video, audio and subtitle tracks from MKV / MP4 files and mux them into MKV without re-encoding.
    </div>

    <div class="toolbar">
        <div class="panel" id="panel-a">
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
                <div class="track-hint">Video, audio and subtitle tracks are read separately from the first readable MKV / MP4. The same ID selection is applied to every file in this folder.</div>
                <div class="track-list" id="tracks-a"><div class="track-empty">Select folder.</div></div>
            </div>
            <div class="track-splitter" role="separator" tabindex="0"
                aria-label="Resize tracks and files" aria-orientation="horizontal"
                title="Drag to resize tracks / files. Arrow keys also work."></div>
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

        <div class="panel" id="panel-b">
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
                <div class="track-hint">Video, audio and subtitle tracks are read separately from the first readable MKV / MP4. The same ID selection is applied to every file in this folder.</div>
                <div class="track-list" id="tracks-b"><div class="track-empty">Select folder.</div></div>
            </div>
            <div class="track-splitter" role="separator" tabindex="0"
                aria-label="Resize tracks and files" aria-orientation="horizontal"
                title="Drag to resize tracks / files. Arrow keys also work."></div>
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
                <option value="solo">Solo — separate output for each selected file</option>
                <option value="single">All selected files — one MKV container</option>
            </select>

            <label id="solo-source" hidden>Solo source:
                <select id="solo-side" onchange="modeChanged()">
                    <option value="a">Folder A</option>
                    <option value="b">Folder B</option>
                </select>
            </label>
            <label title="Overwrite only after muxing finishes without warnings. Warnings keep the old file and save a numbered copy.">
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
            <button hidden id="report-button" onclick="openReport()">Podsumowanie</button>
            <button class="primary" id="start-button" onclick="startMux()">START</button>
        </div>

        <div class="small" id="mode-hint">
            A file from Folder A and a file from Folder B with the same number form one pair.
            For each folder, choose the exact track IDs independently. Example: A = VIDEO ID 0 + AUDIO ID 1, B = AUDIO ID 1 only.
        </div>

        <div style="margin-top:12px">
            <progress id="progress" max="1" value="0"></progress>
            <div class="status" id="status">Ready.</div>
            <details id="log-details">
                <summary>Log mkvmerge</summary>
                <div class="row">
                    <button onclick="copyLog()">Kopiuj log</button>
                    <button onclick="document.getElementById('mux-log').value = ''">Wyczyść log</button>
                    <span id="copy-status" class="small"></span>
                </div>
                <textarea id="mux-log" readonly spellcheck="false" aria-label="Log mkvmerge"></textarea>
            </details>
        </div>
    </div>
</div>

<dialog id="language-settings">
    <h2>Quick language settings</h2>
    <label for="quick-language">Target language:</label>
    <select id="quick-language">
            <optgroup label="Common languages">
                <option value="pol">pol / Polski</option>
                <option value="eng">eng / English</option>
                <option value="jpn">jpn / Japanese</option>
                <option value="ger">ger / German</option>
                <option value="fre">fre / French</option>
                <option value="spa">spa / Spanish</option>
                <option value="ita">ita / Italian</option>
                <option value="por">por / Portuguese</option>
                <option value="rus">rus / Russian</option>
                <option value="ukr">ukr / Ukrainian</option>
                <option value="cze">cze / Czech</option>
                <option value="slo">slo / Slovak</option>
                <option value="kor">kor / Korean</option>
                <option value="chi">chi / Chinese</option>
                <option value="ara">ara / Arabic</option>
                <option value="dut">dut / Dutch</option>
                <option value="swe">swe / Swedish</option>
                <option value="nor">nor / Norwegian</option>
                <option value="dan">dan / Danish</option>
                <option value="fin">fin / Finnish</option>
                <option value="hun">hun / Hungarian</option>
                <option value="rum">rum / Romanian</option>
                <option value="tur">tur / Turkish</option>
                <option value="gre">gre / Greek</option>
                <option value="vie">vie / Vietnamese</option>
                <option value="tha">tha / Thai</option>
                <option value="hin">hin / Hindi</option>
                <option value="heb">heb / Hebrew</option>
                <option value="ind">ind / Indonesian</option>
            </optgroup>
            <optgroup label="Other languages (ISO 639-2)">
                <option value="abk">abk / Abkhazian</option>
                <option value="ace">ace / Achinese</option>
                <option value="ach">ach / Acoli</option>
                <option value="ada">ada / Adangme</option>
                <option value="ady">ady / Adyghe; Adygei</option>
                <option value="aar">aar / Afar</option>
                <option value="afh">afh / Afrihili</option>
                <option value="afr">afr / Afrikaans</option>
                <option value="afa">afa / Afro-Asiatic languages</option>
                <option value="ain">ain / Ainu</option>
                <option value="aka">aka / Akan</option>
                <option value="akk">akk / Akkadian</option>
                <option value="alb">alb / Albanian</option>
                <option value="ale">ale / Aleut</option>
                <option value="alg">alg / Algonquian languages</option>
                <option value="tut">tut / Altaic languages</option>
                <option value="amh">amh / Amharic</option>
                <option value="anp">anp / Angika</option>
                <option value="apa">apa / Apache languages</option>
                <option value="arg">arg / Aragonese</option>
                <option value="arp">arp / Arapaho</option>
                <option value="arw">arw / Arawak</option>
                <option value="arm">arm / Armenian</option>
                <option value="rup">rup / Aromanian; Arumanian; Macedo-Romanian</option>
                <option value="art">art / Artificial languages</option>
                <option value="asm">asm / Assamese</option>
                <option value="ast">ast / Asturian; Bable; Leonese; Asturleonese</option>
                <option value="ath">ath / Athapascan languages</option>
                <option value="aus">aus / Australian languages</option>
                <option value="map">map / Austronesian languages</option>
                <option value="ava">ava / Avaric</option>
                <option value="ave">ave / Avestan</option>
                <option value="awa">awa / Awadhi</option>
                <option value="aym">aym / Aymara</option>
                <option value="aze">aze / Azerbaijani</option>
                <option value="ban">ban / Balinese</option>
                <option value="bat">bat / Baltic languages</option>
                <option value="bal">bal / Baluchi</option>
                <option value="bam">bam / Bambara</option>
                <option value="bai">bai / Bamileke languages</option>
                <option value="bad">bad / Banda languages</option>
                <option value="bnt">bnt / Bantu (Other)</option>
                <option value="bas">bas / Basa</option>
                <option value="bak">bak / Bashkir</option>
                <option value="baq">baq / Basque</option>
                <option value="btk">btk / Batak languages</option>
                <option value="bej">bej / Beja; Bedawiyet</option>
                <option value="bel">bel / Belarusian</option>
                <option value="bem">bem / Bemba</option>
                <option value="ben">ben / Bengali</option>
                <option value="ber">ber / Berber languages</option>
                <option value="bho">bho / Bhojpuri</option>
                <option value="bih">bih / Bihari languages</option>
                <option value="bik">bik / Bikol</option>
                <option value="bin">bin / Bini; Edo</option>
                <option value="bis">bis / Bislama</option>
                <option value="byn">byn / Blin; Bilin</option>
                <option value="zbl">zbl / Blissymbols; Blissymbolics; Bliss</option>
                <option value="nob">nob / Bokmål, Norwegian; Norwegian Bokmål</option>
                <option value="bos">bos / Bosnian</option>
                <option value="bra">bra / Braj</option>
                <option value="bre">bre / Breton</option>
                <option value="bug">bug / Buginese</option>
                <option value="bul">bul / Bulgarian</option>
                <option value="bua">bua / Buriat</option>
                <option value="bur">bur / Burmese</option>
                <option value="cad">cad / Caddo</option>
                <option value="cat">cat / Catalan; Valencian</option>
                <option value="cau">cau / Caucasian languages</option>
                <option value="ceb">ceb / Cebuano</option>
                <option value="cel">cel / Celtic languages</option>
                <option value="cai">cai / Central American Indian languages</option>
                <option value="khm">khm / Central Khmer</option>
                <option value="chg">chg / Chagatai</option>
                <option value="cmc">cmc / Chamic languages</option>
                <option value="cha">cha / Chamorro</option>
                <option value="che">che / Chechen</option>
                <option value="chr">chr / Cherokee</option>
                <option value="chy">chy / Cheyenne</option>
                <option value="chb">chb / Chibcha</option>
                <option value="nya">nya / Chichewa; Chewa; Nyanja</option>
                <option value="chn">chn / Chinook jargon</option>
                <option value="chp">chp / Chipewyan; Dene Suline</option>
                <option value="cho">cho / Choctaw</option>
                <option value="chu">chu / Church Slavic; Old Slavonic; Church Slavonic; Old Bulgarian; Old Church Slavonic</option>
                <option value="chk">chk / Chuukese</option>
                <option value="chv">chv / Chuvash</option>
                <option value="nwc">nwc / Classical Newari; Old Newari; Classical Nepal Bhasa</option>
                <option value="syc">syc / Classical Syriac</option>
                <option value="cop">cop / Coptic</option>
                <option value="cor">cor / Cornish</option>
                <option value="cos">cos / Corsican</option>
                <option value="cre">cre / Cree</option>
                <option value="mus">mus / Creek</option>
                <option value="crp">crp / Creoles and pidgins</option>
                <option value="cpe">cpe / Creoles and pidgins, English based</option>
                <option value="cpf">cpf / Creoles and pidgins, French-based</option>
                <option value="cpp">cpp / Creoles and pidgins, Portuguese-based</option>
                <option value="crh">crh / Crimean Tatar; Crimean Turkish</option>
                <option value="hrv">hrv / Croatian</option>
                <option value="cus">cus / Cushitic languages</option>
                <option value="dak">dak / Dakota</option>
                <option value="dar">dar / Dargwa</option>
                <option value="del">del / Delaware</option>
                <option value="din">din / Dinka</option>
                <option value="div">div / Divehi; Dhivehi; Maldivian</option>
                <option value="doi">doi / Dogri</option>
                <option value="dgr">dgr / Dogrib</option>
                <option value="dra">dra / Dravidian languages</option>
                <option value="dua">dua / Duala</option>
                <option value="dum">dum / Dutch, Middle (ca. 1050-1350)</option>
                <option value="dyu">dyu / Dyula</option>
                <option value="dzo">dzo / Dzongkha</option>
                <option value="frs">frs / Eastern Frisian</option>
                <option value="efi">efi / Efik</option>
                <option value="egy">egy / Egyptian (Ancient)</option>
                <option value="eka">eka / Ekajuk</option>
                <option value="elx">elx / Elamite</option>
                <option value="enm">enm / English, Middle (1100-1500)</option>
                <option value="ang">ang / English, Old (ca. 450-1100)</option>
                <option value="myv">myv / Erzya</option>
                <option value="epo">epo / Esperanto</option>
                <option value="est">est / Estonian</option>
                <option value="ewe">ewe / Ewe</option>
                <option value="ewo">ewo / Ewondo</option>
                <option value="fan">fan / Fang</option>
                <option value="fat">fat / Fanti</option>
                <option value="fao">fao / Faroese</option>
                <option value="fij">fij / Fijian</option>
                <option value="fil">fil / Filipino; Pilipino</option>
                <option value="fiu">fiu / Finno-Ugrian languages</option>
                <option value="fon">fon / Fon</option>
                <option value="frm">frm / French, Middle (ca. 1400-1600)</option>
                <option value="fro">fro / French, Old (842-ca. 1400)</option>
                <option value="fur">fur / Friulian</option>
                <option value="ful">ful / Fulah</option>
                <option value="gaa">gaa / Ga</option>
                <option value="gla">gla / Gaelic; Scottish Gaelic</option>
                <option value="car">car / Galibi Carib</option>
                <option value="glg">glg / Galician</option>
                <option value="lug">lug / Ganda</option>
                <option value="gay">gay / Gayo</option>
                <option value="gba">gba / Gbaya</option>
                <option value="gez">gez / Geez</option>
                <option value="geo">geo / Georgian</option>
                <option value="gmh">gmh / German, Middle High (ca. 1050-1500)</option>
                <option value="goh">goh / German, Old High (ca. 750-1050)</option>
                <option value="gem">gem / Germanic languages</option>
                <option value="gil">gil / Gilbertese</option>
                <option value="gon">gon / Gondi</option>
                <option value="gor">gor / Gorontalo</option>
                <option value="got">got / Gothic</option>
                <option value="grb">grb / Grebo</option>
                <option value="grc">grc / Greek, Ancient (to 1453)</option>
                <option value="grn">grn / Guarani</option>
                <option value="guj">guj / Gujarati</option>
                <option value="gwi">gwi / Gwich&#x27;in</option>
                <option value="hai">hai / Haida</option>
                <option value="hat">hat / Haitian; Haitian Creole</option>
                <option value="hau">hau / Hausa</option>
                <option value="haw">haw / Hawaiian</option>
                <option value="her">her / Herero</option>
                <option value="hil">hil / Hiligaynon</option>
                <option value="him">him / Himachali languages; Western Pahari languages</option>
                <option value="hmo">hmo / Hiri Motu</option>
                <option value="hit">hit / Hittite</option>
                <option value="hmn">hmn / Hmong; Mong</option>
                <option value="hup">hup / Hupa</option>
                <option value="iba">iba / Iban</option>
                <option value="ice">ice / Icelandic</option>
                <option value="ido">ido / Ido</option>
                <option value="ibo">ibo / Igbo</option>
                <option value="ijo">ijo / Ijo languages</option>
                <option value="ilo">ilo / Iloko</option>
                <option value="smn">smn / Inari Sami</option>
                <option value="inc">inc / Indic languages</option>
                <option value="ine">ine / Indo-European languages</option>
                <option value="inh">inh / Ingush</option>
                <option value="ina">ina / Interlingua (International Auxiliary Language Association)</option>
                <option value="ile">ile / Interlingue; Occidental</option>
                <option value="iku">iku / Inuktitut</option>
                <option value="ipk">ipk / Inupiaq</option>
                <option value="ira">ira / Iranian languages</option>
                <option value="gle">gle / Irish</option>
                <option value="mga">mga / Irish, Middle (900-1200)</option>
                <option value="sga">sga / Irish, Old (to 900)</option>
                <option value="iro">iro / Iroquoian languages</option>
                <option value="jav">jav / Javanese</option>
                <option value="jrb">jrb / Judeo-Arabic</option>
                <option value="jpr">jpr / Judeo-Persian</option>
                <option value="kbd">kbd / Kabardian</option>
                <option value="kab">kab / Kabyle</option>
                <option value="kac">kac / Kachin; Jingpho</option>
                <option value="kal">kal / Kalaallisut; Greenlandic</option>
                <option value="xal">xal / Kalmyk; Oirat</option>
                <option value="kam">kam / Kamba</option>
                <option value="kan">kan / Kannada</option>
                <option value="kau">kau / Kanuri</option>
                <option value="kaa">kaa / Kara-Kalpak</option>
                <option value="krc">krc / Karachay-Balkar</option>
                <option value="krl">krl / Karelian</option>
                <option value="kar">kar / Karen languages</option>
                <option value="kas">kas / Kashmiri</option>
                <option value="csb">csb / Kashubian</option>
                <option value="kaw">kaw / Kawi</option>
                <option value="kaz">kaz / Kazakh</option>
                <option value="kha">kha / Khasi</option>
                <option value="khi">khi / Khoisan languages</option>
                <option value="kho">kho / Khotanese; Sakan</option>
                <option value="kik">kik / Kikuyu; Gikuyu</option>
                <option value="kmb">kmb / Kimbundu</option>
                <option value="kin">kin / Kinyarwanda</option>
                <option value="kir">kir / Kirghiz; Kyrgyz</option>
                <option value="tlh">tlh / Klingon; tlhIngan-Hol</option>
                <option value="kom">kom / Komi</option>
                <option value="kon">kon / Kongo</option>
                <option value="kok">kok / Konkani</option>
                <option value="kos">kos / Kosraean</option>
                <option value="kpe">kpe / Kpelle</option>
                <option value="kro">kro / Kru languages</option>
                <option value="kua">kua / Kuanyama; Kwanyama</option>
                <option value="kum">kum / Kumyk</option>
                <option value="kur">kur / Kurdish</option>
                <option value="kru">kru / Kurukh</option>
                <option value="kut">kut / Kutenai</option>
                <option value="lad">lad / Ladino</option>
                <option value="lah">lah / Lahnda</option>
                <option value="lam">lam / Lamba</option>
                <option value="day">day / Land Dayak languages</option>
                <option value="lao">lao / Lao</option>
                <option value="lat">lat / Latin</option>
                <option value="lav">lav / Latvian</option>
                <option value="lez">lez / Lezghian</option>
                <option value="lim">lim / Limburgan; Limburger; Limburgish</option>
                <option value="lin">lin / Lingala</option>
                <option value="lit">lit / Lithuanian</option>
                <option value="jbo">jbo / Lojban</option>
                <option value="nds">nds / Low German; Low Saxon; German, Low; Saxon, Low</option>
                <option value="dsb">dsb / Lower Sorbian</option>
                <option value="loz">loz / Lozi</option>
                <option value="lub">lub / Luba-Katanga</option>
                <option value="lua">lua / Luba-Lulua</option>
                <option value="lui">lui / Luiseno</option>
                <option value="smj">smj / Lule Sami</option>
                <option value="lun">lun / Lunda</option>
                <option value="luo">luo / Luo (Kenya and Tanzania)</option>
                <option value="lus">lus / Lushai</option>
                <option value="ltz">ltz / Luxembourgish; Letzeburgesch</option>
                <option value="mac">mac / Macedonian</option>
                <option value="mad">mad / Madurese</option>
                <option value="mag">mag / Magahi</option>
                <option value="mai">mai / Maithili</option>
                <option value="mak">mak / Makasar</option>
                <option value="mlg">mlg / Malagasy</option>
                <option value="may">may / Malay</option>
                <option value="mal">mal / Malayalam</option>
                <option value="mlt">mlt / Maltese</option>
                <option value="mnc">mnc / Manchu</option>
                <option value="mdr">mdr / Mandar</option>
                <option value="man">man / Mandingo</option>
                <option value="mni">mni / Manipuri</option>
                <option value="mno">mno / Manobo languages</option>
                <option value="glv">glv / Manx</option>
                <option value="mao">mao / Maori</option>
                <option value="arn">arn / Mapudungun; Mapuche</option>
                <option value="mar">mar / Marathi</option>
                <option value="chm">chm / Mari</option>
                <option value="mah">mah / Marshallese</option>
                <option value="mwr">mwr / Marwari</option>
                <option value="mas">mas / Masai</option>
                <option value="myn">myn / Mayan languages</option>
                <option value="men">men / Mende</option>
                <option value="mic">mic / Mi&#x27;kmaq; Micmac</option>
                <option value="min">min / Minangkabau</option>
                <option value="mwl">mwl / Mirandese</option>
                <option value="moh">moh / Mohawk</option>
                <option value="mdf">mdf / Moksha</option>
                <option value="mkh">mkh / Mon-Khmer languages</option>
                <option value="lol">lol / Mongo</option>
                <option value="mon">mon / Mongolian</option>
                <option value="cnr">cnr / Montenegrin</option>
                <option value="mos">mos / Mossi</option>
                <option value="mun">mun / Munda languages</option>
                <option value="nqo">nqo / N&#x27;Ko</option>
                <option value="nah">nah / Nahuatl languages</option>
                <option value="nau">nau / Nauru</option>
                <option value="nav">nav / Navajo; Navaho</option>
                <option value="nde">nde / Ndebele, North; North Ndebele</option>
                <option value="nbl">nbl / Ndebele, South; South Ndebele</option>
                <option value="ndo">ndo / Ndonga</option>
                <option value="nap">nap / Neapolitan</option>
                <option value="new">new / Nepal Bhasa; Newari</option>
                <option value="nep">nep / Nepali</option>
                <option value="nia">nia / Nias</option>
                <option value="nic">nic / Niger-Kordofanian languages</option>
                <option value="ssa">ssa / Nilo-Saharan languages</option>
                <option value="niu">niu / Niuean</option>
                <option value="nog">nog / Nogai</option>
                <option value="non">non / Norse, Old</option>
                <option value="nai">nai / North American Indian languages</option>
                <option value="frr">frr / Northern Frisian</option>
                <option value="sme">sme / Northern Sami</option>
                <option value="nno">nno / Norwegian Nynorsk; Nynorsk, Norwegian</option>
                <option value="nub">nub / Nubian languages</option>
                <option value="nym">nym / Nyamwezi</option>
                <option value="nyn">nyn / Nyankole</option>
                <option value="nyo">nyo / Nyoro</option>
                <option value="nzi">nzi / Nzima</option>
                <option value="oci">oci / Occitan (post 1500); Provençal</option>
                <option value="arc">arc / Official Aramaic (700-300 BCE); Imperial Aramaic (700-300 BCE)</option>
                <option value="oji">oji / Ojibwa</option>
                <option value="ori">ori / Oriya</option>
                <option value="orm">orm / Oromo</option>
                <option value="osa">osa / Osage</option>
                <option value="oss">oss / Ossetian; Ossetic</option>
                <option value="oto">oto / Otomian languages</option>
                <option value="pal">pal / Pahlavi</option>
                <option value="pau">pau / Palauan</option>
                <option value="pli">pli / Pali</option>
                <option value="pam">pam / Pampanga; Kapampangan</option>
                <option value="pag">pag / Pangasinan</option>
                <option value="pan">pan / Panjabi; Punjabi</option>
                <option value="pap">pap / Papiamento</option>
                <option value="paa">paa / Papuan languages</option>
                <option value="nso">nso / Pedi; Sepedi; Northern Sotho</option>
                <option value="per">per / Persian</option>
                <option value="peo">peo / Persian, Old (ca. 600-400 B.C.)</option>
                <option value="phi">phi / Philippine languages</option>
                <option value="phn">phn / Phoenician</option>
                <option value="pon">pon / Pohnpeian</option>
                <option value="pra">pra / Prakrit languages</option>
                <option value="pro">pro / Provençal, Old (to 1500)</option>
                <option value="pus">pus / Pushto; Pashto</option>
                <option value="que">que / Quechua</option>
                <option value="raj">raj / Rajasthani</option>
                <option value="rap">rap / Rapanui</option>
                <option value="rar">rar / Rarotongan; Cook Islands Maori</option>
                <option value="roa">roa / Romance languages</option>
                <option value="roh">roh / Romansh</option>
                <option value="rom">rom / Romany</option>
                <option value="run">run / Rundi</option>
                <option value="sal">sal / Salishan languages</option>
                <option value="sam">sam / Samaritan Aramaic</option>
                <option value="smi">smi / Sami languages</option>
                <option value="smo">smo / Samoan</option>
                <option value="sad">sad / Sandawe</option>
                <option value="sag">sag / Sango</option>
                <option value="san">san / Sanskrit</option>
                <option value="sat">sat / Santali</option>
                <option value="srd">srd / Sardinian</option>
                <option value="sas">sas / Sasak</option>
                <option value="sco">sco / Scots</option>
                <option value="sel">sel / Selkup</option>
                <option value="sem">sem / Semitic languages</option>
                <option value="srp">srp / Serbian</option>
                <option value="srr">srr / Serer</option>
                <option value="shn">shn / Shan</option>
                <option value="sna">sna / Shona</option>
                <option value="iii">iii / Sichuan Yi; Nuosu</option>
                <option value="scn">scn / Sicilian</option>
                <option value="sid">sid / Sidamo</option>
                <option value="sgn">sgn / Sign Languages</option>
                <option value="bla">bla / Siksika</option>
                <option value="snd">snd / Sindhi</option>
                <option value="sin">sin / Sinhala; Sinhalese</option>
                <option value="sit">sit / Sino-Tibetan languages</option>
                <option value="sio">sio / Siouan languages</option>
                <option value="sms">sms / Skolt Sami</option>
                <option value="den">den / Slave (Athapascan)</option>
                <option value="sla">sla / Slavic languages</option>
                <option value="slv">slv / Slovenian</option>
                <option value="sog">sog / Sogdian</option>
                <option value="som">som / Somali</option>
                <option value="son">son / Songhai languages</option>
                <option value="snk">snk / Soninke</option>
                <option value="wen">wen / Sorbian languages</option>
                <option value="sot">sot / Sotho, Southern</option>
                <option value="sai">sai / South American Indian (Other)</option>
                <option value="alt">alt / Southern Altai</option>
                <option value="sma">sma / Southern Sami</option>
                <option value="srn">srn / Sranan Tongo</option>
                <option value="zgh">zgh / Standard Moroccan Tamazight</option>
                <option value="suk">suk / Sukuma</option>
                <option value="sux">sux / Sumerian</option>
                <option value="sun">sun / Sundanese</option>
                <option value="sus">sus / Susu</option>
                <option value="swa">swa / Swahili</option>
                <option value="ssw">ssw / Swati</option>
                <option value="gsw">gsw / Swiss German; Alemannic; Alsatian</option>
                <option value="syr">syr / Syriac</option>
                <option value="tgl">tgl / Tagalog</option>
                <option value="tah">tah / Tahitian</option>
                <option value="tai">tai / Tai languages</option>
                <option value="tgk">tgk / Tajik</option>
                <option value="tmh">tmh / Tamashek</option>
                <option value="tam">tam / Tamil</option>
                <option value="tat">tat / Tatar</option>
                <option value="tel">tel / Telugu</option>
                <option value="ter">ter / Tereno</option>
                <option value="tet">tet / Tetum</option>
                <option value="tib">tib / Tibetan</option>
                <option value="tig">tig / Tigre</option>
                <option value="tir">tir / Tigrinya</option>
                <option value="tem">tem / Timne</option>
                <option value="tiv">tiv / Tiv</option>
                <option value="tli">tli / Tlingit</option>
                <option value="tpi">tpi / Tok Pisin</option>
                <option value="tkl">tkl / Tokelau</option>
                <option value="tog">tog / Tonga (Nyasa)</option>
                <option value="ton">ton / Tonga (Tonga Islands)</option>
                <option value="tsi">tsi / Tsimshian</option>
                <option value="tso">tso / Tsonga</option>
                <option value="tsn">tsn / Tswana</option>
                <option value="tum">tum / Tumbuka</option>
                <option value="tup">tup / Tupi languages</option>
                <option value="ota">ota / Turkish, Ottoman (1500-1928)</option>
                <option value="tuk">tuk / Turkmen</option>
                <option value="tvl">tvl / Tuvalu</option>
                <option value="tyv">tyv / Tuvinian</option>
                <option value="twi">twi / Twi</option>
                <option value="udm">udm / Udmurt</option>
                <option value="uga">uga / Ugaritic</option>
                <option value="uig">uig / Uighur; Uyghur</option>
                <option value="umb">umb / Umbundu</option>
                <option value="hsb">hsb / Upper Sorbian</option>
                <option value="urd">urd / Urdu</option>
                <option value="uzb">uzb / Uzbek</option>
                <option value="vai">vai / Vai</option>
                <option value="ven">ven / Venda</option>
                <option value="vol">vol / Volapük</option>
                <option value="vot">vot / Votic</option>
                <option value="wak">wak / Wakashan languages</option>
                <option value="wal">wal / Walamo</option>
                <option value="wln">wln / Walloon</option>
                <option value="war">war / Waray</option>
                <option value="was">was / Washo</option>
                <option value="wel">wel / Welsh</option>
                <option value="fry">fry / Western Frisian</option>
                <option value="wol">wol / Wolof</option>
                <option value="xho">xho / Xhosa</option>
                <option value="sah">sah / Yakut</option>
                <option value="yao">yao / Yao</option>
                <option value="yap">yap / Yapese</option>
                <option value="yid">yid / Yiddish</option>
                <option value="yor">yor / Yoruba</option>
                <option value="ypk">ypk / Yupik languages</option>
                <option value="znd">znd / Zande languages</option>
                <option value="zap">zap / Zapotec</option>
                <option value="zza">zza / Zaza; Dimili; Dimli; Kirdki; Kirmanjki; Zazaki</option>
                <option value="zen">zen / Zenaga</option>
                <option value="zha">zha / Zhuang; Chuang</option>
                <option value="zul">zul / Zulu</option>
                <option value="zun">zun / Zuni</option>
            </optgroup>
    </select>
    <div class="small">The quick button changes an undefined track (und) to this language.
        The setting is saved between sessions. Existing track edits are not changed.</div>
    <div id="language-settings-error" role="alert"></div>
    <div class="row">
        <button onclick="document.getElementById('quick-language').value = 'pol'">Reset to Polski</button>
        <button id="language-settings-cancel" onclick="closeLanguageSettings()">Cancel</button>
        <button class="primary" id="language-settings-save" onclick="saveLanguageSettings()">Save</button>
    </div>
</dialog>

<dialog id="batch-report" aria-labelledby="report-title" lang="pl">
    <header>
        <h2 id="report-title">Podsumowanie kolejki</h2>
        <div id="report-counts"></div>
    </header>
    <div id="report-list"></div>
    <footer>
        <button onclick="copyReport()">Kopiuj raport</button>
        <span class="small" id="report-copy-status" role="status"></span>
        <button class="primary" autofocus onclick="document.getElementById('batch-report').close()">Zamknij</button>
    </footer>
</dialog>

<script>
const state = {
    a: [],
    b: [],
    tracks: { a: [], b: [] },
    quickLanguage: "pol"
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

function isUndefinedLanguage(track) {
    const code = String(track.language || "").trim().toLowerCase();
    return !code || code === "und" || code.startsWith("und-");
}

function openLanguageSettings() {
    document.getElementById("quick-language").value = state.quickLanguage;
    document.getElementById("language-settings-error").textContent = "";
    document.getElementById("language-settings").showModal();
}

function closeLanguageSettings() {
    document.getElementById("language-settings").close();
}

async function saveLanguageSettings() {
    const save = document.getElementById("language-settings-save");
    const cancel = document.getElementById("language-settings-cancel");
    const error = document.getElementById("language-settings-error");
    save.disabled = cancel.disabled = true;
    error.textContent = "";
    try {
        const result = await pywebview.api.set_quick_language(document.getElementById("quick-language").value);
        if (!result || !result.ok) throw new Error(result?.error || "Failed to save settings.");
        state.quickLanguage = result.quickLanguage;
        for (const side of ["a", "b"]) {
            if (state.tracks[side].length) renderTracks(side);
        }
        closeLanguageSettings();
    } catch (err) {
        error.textContent = String(err);
    } finally {
        save.disabled = cancel.disabled = false;
    }
}

function toggleTrackLanguage(side, index) {
    const track = state.tracks[side][index];
    if (!track) return;
    if (track.languageOverride) delete track.languageOverride;
    else if (isUndefinedLanguage(track)) track.languageOverride = state.quickLanguage;
    renderTracks(side);
}

function renderTracks(side) {
    const el = document.getElementById(`tracks-${side}`);
    const tracks = state.tracks[side] || [];

    if (!tracks.length) {
        el.innerHTML = `<div class="track-empty">No tracks were detected.</div>`;
        return;
    }

    const scrollTop = el.scrollTop;
    el.innerHTML = tracks.map((track, index) => {
        const effectiveLanguage = track.languageOverride || track.language || "und";
        const meta = [
            track.codec,
            `language: ${effectiveLanguage}`,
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
                <div class="track-actions">
                    <div class="track-meta" title="${escapeHtml(meta)}">${escapeHtml(meta || "—")}</div>
                    ${track.languageOverride
                        ? `<button class="lang-quick applied" title="Undo language change" onclick="toggleTrackLanguage('${side}', ${index})">${escapeHtml(track.languageOverride)} &#8630;</button>`
                        : isUndefinedLanguage(track)
                            ? `<button class="lang-quick" title="Set language to ${escapeHtml(state.quickLanguage)} for this track ID in all selected files" onclick="toggleTrackLanguage('${side}', ${index})">und &rarr; ${escapeHtml(state.quickLanguage)}</button>`
                            : ""}
                </div>
            </div>
        `;
    }).join("");
    el.scrollTop = scrollTop;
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
    const previous = state.tracks[side] || [];
    state.tracks[side] = (result.tracks || []).map(track => {
        const old = previous.find(t => t.id === track.id && t.type === track.type &&
            t.codec === track.codec && t.language === track.language);
        if (old?.languageOverride) track.languageOverride = old.languageOverride;
        return track;
    });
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
    } else if (result.sample && result.sample !== state[side][0]?.name) {
        setStatus(`Tracks read from ${result.sample}. Earlier files could not be read.`, "warning");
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
    const mode = document.getElementById("mode").value;
    const single = mode === "single";
    const solo = mode === "solo";
    const side = document.getElementById("solo-side").value;
    document.getElementById("solo-source").hidden = !solo;
    document.querySelector(".toolbar").classList.toggle("solo", solo);
    for (const source of ["a", "b"]) {
        document.getElementById(`panel-${source}`).hidden = solo && source !== side;
    }
    document.getElementById("mode-hint").textContent = solo
        ? "Solo: each selected MKV / MP4 from the chosen folder creates its own output with only the selected tracks. Numbers are ignored."
        : single ? "All selected inputs from both folders are muxed into one MKV container."
        : "Files from A and B with the same number form a pair. Select track IDs independently for each folder.";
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
        languageOverride: track.languageOverride || null,
        name: track.name || "",
        selected: !!track.selected
    }));
}

function updatePairStatus() {
    const aCount = state.a.length;
    const bCount = state.b.length;
    if (aCount || bCount) {
        setStatus(`Loaded: Folder A = ${aCount} files, Folder B = ${bCount} files.`, "info");
    }
}

let reportText = "";

function openReport() {
    const dialog = document.getElementById("batch-report");
    document.getElementById("report-copy-status").textContent = "";
    dialog.showModal();
    document.getElementById("report-list").scrollTop = 0;
}

function showBatchResult(result) {
    const {summary, errors, warningDetails, outputs, warnings, unpaired} = result;
    const list = document.getElementById("report-list");
    list.replaceChildren();
    document.getElementById("report-counts").textContent = summary;
    const report = [summary];

    function add(parent, tag, text, className = "") {
        const node = document.createElement(tag);
        node.className = className;
        node.textContent = text;
        parent.appendChild(node);
        return node;
    }

    function section(title, count, kind) {
        const group = add(list, "section", "", kind);
        const heading = title + " (" + count + ")";
        add(group, "h3", heading);
        report.push("", heading);
        return group;
    }

    function issues(title, items, kind) {
        if (!items.length) return;
        const group = section(title, items.length, kind);
        for (const item of items) {
            const names = item.inputs.map(path => path.split(/[\\/]/).pop());
            const details = add(group, "details", "");
            details.open = errors.length + warningDetails.length <= 6;
            add(details, "summary", names.join(" + "));
            const label = kind === "errors" ? "Nie zapisano" : "Zapisano";
            const paths = [...item.inputs, label + ": " + item.output].join("\n");
            add(details, "div", paths, "paths");
            add(details, "div", item.message, "reason");
            report.push("", paths, item.message);
        }
    }

    issues("Błędy", errors, "errors");
    issues("Ostrzeżenia", warningDetails, "warnings");
    const warned = new Set(warnings);
    const clean = outputs.filter(path => !warned.has(path));
    for (const [title, paths, kind] of [
        ["Pominięte bez pary", unpaired, "unpaired"],
        ["Zapisane bez uwag", clean, "saved"]
    ]) {
        if (!paths.length) continue;
        const group = section(title, paths.length, kind);
        for (const path of paths) {
            add(group, "div", path, "file");
            report.push(path);
        }
    }

    reportText = report.join("\n");
    document.getElementById("report-button").hidden = false;
    const kind = errors.length ? "error" : warnings.length || unpaired.length ? "warning" : "success";
    setStatus(summary, kind, false);
    appendLog(reportText);
    if (kind !== "success") openReport();
}

async function copyReport() {
    const status = document.getElementById("report-copy-status");
    try {
        await navigator.clipboard.writeText(reportText);
        status.textContent = "Skopiowano.";
    } catch (_) {
        const field = document.createElement("textarea");
        field.readOnly = true;
        field.value = reportText;
        document.getElementById("batch-report").appendChild(field);
        field.select();
        if (document.execCommand("copy")) {
            field.remove();
            status.textContent = "Skopiowano.";
        } else {
            status.textContent = "Naciśnij Ctrl+C, aby skopiować raport.";
            field.addEventListener("blur", () => field.remove(), {once: true});
        }
    }
}

async function startMux() {
    const btn = document.getElementById("start-button");
    btn.disabled = true;
    document.getElementById("report-button").hidden = true;
    setProgress(0, 1, "Przygotowywanie kolejki…");

    try {
        const payload = {
            mode: document.getElementById("mode").value,
            soloSide: document.getElementById("solo-side").value,
            overwrite: document.getElementById("overwrite").checked,
            outputFolder: document.getElementById("output-folder").value.trim(),
            singleName: document.getElementById("single-name").value.trim(),
            itemsA: collect("a"),
            itemsB: collect("b"),
            tracksA: collectTracks("a"),
            tracksB: collectTracks("b")
        };

        const result = await pywebview.api.start_mux(payload);
        if (result.summary) {
            showBatchResult(result);
        } else {
            setStatus(result.error || "Nie udało się rozpocząć kolejki.", "error");
        }
    } catch (err) {
        setStatus(String(err), "error");
    } finally {
        btn.disabled = false;
    }
}

window.appendLog = function(message) {
    const log = document.getElementById("mux-log");
    const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
    log.value += String(message) + "\n";
    if (atEnd) log.scrollTop = log.scrollHeight;
};

async function copyLog() {
    const log = document.getElementById("mux-log");
    const status = document.getElementById("copy-status");
    try {
        if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error();
        await navigator.clipboard.writeText(log.value);
        status.textContent = "Skopiowano.";
    } catch (_) {
        log.focus();
        log.select();
        status.textContent = document.execCommand("copy") ? "Skopiowano." : "Naciśnij Ctrl+C, aby skopiować zaznaczony log.";
    }
}

window.setStatus = function(message, kind="info", log = true) {
    const el = document.getElementById("status");
    el.textContent = message;
    el.className = `status ${kind}`;
    if (!log) return;
    if (kind !== "info") appendLog(`[${kind}] ${message}`);
    if (kind === "error" || kind === "warning") document.getElementById("log-details").open = true;
};

window.setProgress = function(done, total, message) {
    const p = document.getElementById("progress");
    p.max = Math.max(1, Number(total));
    p.value = Number(done);
    if (message) setStatus(message, "info");
};

document.querySelectorAll(".track-splitter").forEach(splitter => {
    const panel = splitter.closest(".panel");
    const tracks = panel.querySelector(".track-list");
    const files = panel.querySelector(".table-wrap");
    function resize(height) {
        const available = tracks.getBoundingClientRect().height + files.getBoundingClientRect().height;
        const max = Math.max(60, available - 100);
        const next = Math.round(Math.max(60, Math.min(height, max)));
        tracks.style.height = `${next}px`;
        tracks.style.maxHeight = "none";
        splitter.setAttribute("aria-valuemin", "60");
        splitter.setAttribute("aria-valuemax", String(Math.round(max)));
        splitter.setAttribute("aria-valuenow", String(next));
    }
    let drag = null;
    splitter.addEventListener("pointerdown", event => {
        if (event.button !== 0) return;
        drag = { y: event.clientY, height: tracks.getBoundingClientRect().height };
        splitter.setPointerCapture(event.pointerId);
        document.body.classList.add("resizing");
        event.preventDefault();
    });
    splitter.addEventListener("pointermove", event => {
        if (drag) resize(drag.height + event.clientY - drag.y);
    });
    function stop() {
        drag = null;
        document.body.classList.remove("resizing");
    }
    splitter.addEventListener("pointerup", stop);
    splitter.addEventListener("pointercancel", stop);
    splitter.addEventListener("lostpointercapture", stop);
    splitter.addEventListener("keydown", event => {
        if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
        event.preventDefault();
        resize(tracks.getBoundingClientRect().height + (event.key === "ArrowDown" ? 20 : -20));
    });
    new ResizeObserver(() => {
        if (tracks.style.height && !panel.hidden) resize(tracks.getBoundingClientRect().height);
    }).observe(panel);
});

async function toggleFullscreen() {
    await pywebview.api.toggle_fullscreen();
}

document.addEventListener("keydown", event => {
    if (event.key === "F11") {
        event.preventDefault();
        toggleFullscreen();
    }
});

window.addEventListener("pywebviewready", async () => {
    const data = await pywebview.api.get_state();
    state.quickLanguage = data.quickLanguage || "pol";
    for (const side of ["a", "b"]) {
        if (state.tracks[side].length) renderTracks(side);
    }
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
        text_select=True,
    )

    webview.start(debug=False)


if __name__ == "__main__":
    main()
