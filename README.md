# MKV Pair Muxer

A lightweight desktop application for batch muxing MKV and MP4 files into Matroska (MKV) containers. Select video, audio and subtitle tracks from two independent source folders, match files by number, and combine them without re-encoding.

MKV Pair Muxer is designed for working with entire seasons, alternative audio tracks, dubbed releases, subtitles and media collections that would otherwise require repetitive manual work in MKVToolNix.

## Features

- **Batch muxing** — process multiple files or entire seasons in one operation.
- **Three muxing modes** — pair files by number, process individual files, or combine multiple inputs into a single MKV.
- **Independent source folders** — configure track selections separately for Folder A and Folder B.
- **Track detection** — display track IDs, types, codecs, languages, names, video resolution, audio channels, sampling rates, and default/forced flags when available.
- **Track selection presets** — All tracks, Video + audio, Video only, and Audio only, with individual track checkboxes.
- **Quick language tagging** — change undefined language tags (`und`) to a configurable target language with one click. Polish (`pol`) is the default.
- **Persistent language preference** — choose from ISO 639-2 language codes in the settings dialog.
- **Natural filename sorting** — sort numbered filenames in human-readable order and assign editable pairing numbers automatically.
- **Output management** — configurable output directory, automatic filenames, optional overwriting and collision-safe filenames.
- **Live feedback** — job progress, mkvmerge output, warnings, errors and a copyable log.
- **Desktop GUI** — dark theme, resizable track/file sections, fullscreen mode (`F11`) and native folder selection dialogs.
- **Lossless remuxing** — no video or audio re-encoding, preserving the quality of the selected streams.

## Requirements

- Python 3.10 or newer (recommended).
- [pywebview](https://github.com/r0x0r/pywebview).
- [MKVToolNix](https://mkvtoolnix.download/), including the `mkvmerge` executable.
- Windows 10/11 is the intended environment for these instructions. Other desktop platforms may work with a suitable pywebview backend and MKVToolNix installation, but compatibility has not been verified.

## Installation

1. Install Python and MKVToolNix.
2. Clone or download this repository and open a terminal in its directory.
3. Install the Python dependency:

   ```bash
   python -m pip install pywebview
   ```

4. Launch the application:

   ```bash
   python MKV_Pair_Muxer.py
   ```

The application searches for `mkvmerge` on the system PATH and in common Windows MKVToolNix installation directories. If it cannot find it, click **Select mkvmerge** and locate `mkvmerge.exe` manually. Use **Test mkvmerge** to verify the executable.

## Muxing modes

| Mode | Description | Output |
| --- | --- | --- |
| Pair by number | Matches selected files in Folder A and Folder B using their assigned numbers. | One MKV per matching pair. |
| Solo | Processes selected files from either Folder A or Folder B independently. Pairing numbers are ignored. | One MKV per input file. |
| All selected files | Muxes selected tracks from at least two input files into one container. | One MKV with a custom filename (`merged.mkv` by default). |

**Note:** All selected files mode combines tracks in the same container. It does not concatenate episodes into a continuous video or automatically synchronize their timelines.

## How to use

### 1. Load source folders

Click **Select folder** in Folder A and, when needed, Folder B. The application scans MKV and MP4 files directly inside each folder, sorts them by filename and assigns sequential numbers starting at 1. Subfolders are not scanned.

All files are initially selected. Use the individual checkboxes or **Select all** / **Deselect all** to control which files will be processed. Edit the **Number** fields to correct episode pairing when necessary.

### 2. Select tracks

Each folder has its own track selection panel. The program identifies tracks using the first naturally sorted media file in that folder. Select the desired video, audio and subtitle streams by ID, or use one of the available presets.

Click **Refresh** to detect the tracks again. The same track ID configuration is applied to every selected file in that folder, so files should have consistent track layouts.

### 3. Configure language tags

A track whose language is undefined (`und`, missing, or an `und-` language variant) displays a quick language button:

```text
ID 1 | AUDIO | AAC | language: und | [und → pol]
```

Click the button to assign the target language. Click the applied-language button again to undo the change before muxing.

To change the default target:

1. Click the gear icon next to **Full screen (F11)**.
2. Select a language, such as `pol / Polski`, `eng / English` or `jpn / Japanese`.
3. Click **Save**. Use **Reset to Polski** followed by **Save** to restore the default.

The target language is remembered between sessions. Changing the preference does not replace overrides already applied to tracks. Language overrides affect only the selected track IDs in the output files; the source files are not edited. Tracks with an existing defined language do not receive the quick-change button. This feature changes metadata, not the spoken language or subtitle text.

### 4. Configure output and start

Select the desired muxing mode and output directory. Selecting Folder A automatically sets the output directory to its `MUXED` subfolder; you can change it with **Output folder**.

In Pair and Solo modes, output names are based on the source filename with `_muxed.mkv` appended to the filename stem. In Pair mode, the name comes from Folder A. In All selected files mode, enter a custom output filename.

If **Overwrite existing outputs** is disabled, existing filenames are preserved and new outputs receive a suffix such as `(2)`. Enable it only if you intend to replace existing output files.

Click **START** to process the jobs sequentially. The progress bar shows completed jobs; the status text can also show the current file's muxing percentage. Expand **Log mkvmerge** to inspect, copy or clear the process log.

## Example: Add Polish audio to a full season

Suppose you have two releases of the same series: high-quality MKV video with original audio and a second MP4 release containing Polish audio.

```text
Folder A/
├── Series.S01E01.1080p.mkv
├── Series.S01E02.1080p.mkv
└── Series.S01E03.1080p.mkv

Folder B/
├── S01E01 - Polish.mp4
├── S01E02 - Polish.mp4
└── S01E03 - Polish.mp4
```

Configure the application as follows (track IDs are examples):

| Source | Track | Action |
| --- | --- | --- |
| Folder A | Video, ID 0 | Keep |
| Folder A | Original audio, ID 1 | Keep |
| Folder A | Subtitles, ID 2 | Keep if needed |
| Folder B | Video, ID 0 | Exclude |
| Folder B | Polish audio, ID 1 | Keep; apply `und → pol` if undefined |

Choose **Pair by number**, verify matching numbers in both folders, and click **START**. The resulting files contain the selected original video, original audio, Polish audio and any selected subtitles, without re-encoding.

```text
Folder A/MUXED/
├── Series.S01E01.1080p_muxed.mkv
├── Series.S01E02.1080p_muxed.mkv
└── Series.S01E03.1080p_muxed.mkv
```

## How it works internally

The project uses Python for filesystem operations, track detection, job construction and subprocess management. The desktop interface is built with HTML, CSS and JavaScript embedded in the Python script and displayed using pywebview. JavaScript communicates with the Python backend through the pywebview API bridge.

Track detection uses JSON identification:

```bash
mkvmerge -J input.mkv
```

The backend constructs an independent set of track selection and language arguments for each input file. A simplified example of the generated command is:

```bash
mkvmerge -o output.mkv --video-tracks 0 --audio-tracks 1 --no-subtitles --no-buttons source.mkv --no-video --audio-tracks 1 --no-subtitles --no-buttons --language 1:pol polish.mp4
```

`mkvmerge` performs the actual remuxing. The application reads its output, displays progress and reports successful jobs, warnings and errors. No custom video encoder or decoder is required.

## Settings

The quick-language preference is stored in a JSON configuration file:

- Windows: `%APPDATA%\MKV Pair Muxer\settings.json`
- Other platforms: `$XDG_CONFIG_HOME/MKV Pair Muxer/settings.json` (defaults to `~/.config/MKV Pair Muxer/settings.json`).

Example:

```json
{
  "quickLanguage": "pol"
}
```

Settings are saved atomically to reduce the risk of a partially written configuration file. Source folders, file selections, track selections and the manually selected mkvmerge path are session-specific and are not saved by this version.

## Important limitations

- Only MKV and MP4 input files are scanned; outputs are always MKV.
- Pairing is based on editable numbers, not on automatic episode identification, media duration or content comparison. Unmatched numbers are skipped with a warning; duplicate numbers within a selected folder are rejected.
- Track IDs and types should be consistent across files within each folder. Only the first file is probed for the shared selection configuration.
- The application does not automatically correct audio delays, different cuts, frame rates or subtitle timing. Verify playback and synchronization before processing a large collection.
- The quick language feature is not a full metadata editor. It does not edit track names or default/forced flags, and it only offers language overrides for undefined tags.
- Attachments, chapters and other container metadata are subject to mkvmerge's default behavior; there are no dedicated controls for them in the current interface.
- Muxing speed depends on storage performance, input size and mkvmerge. Remuxing does not reduce file size through compression.
- A fatal muxing error stops the batch; check the log for details.

## Technologies

- Python
- pywebview
- HTML, CSS and JavaScript
- MKVToolNix / mkvmerge

## Acknowledgements

MKV Pair Muxer uses [MKVToolNix](https://mkvtoolnix.download/) for Matroska identification and muxing, and [pywebview](https://github.com/r0x0r/pywebview) for its desktop interface.
