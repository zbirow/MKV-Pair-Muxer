# MKV Pair Muxer

Desktop Python + WebView application for batch muxing MKV files using `mkvmerge` from MKVToolNix.

## Core rule

Folder A and Folder B are treated as two separate sources. Files are paired by number, and **for each source you independently choose the exact track IDs** that should be included in the output.

Example:

```text
Folder A
  [x] ID 0  VIDEO
  [x] ID 1  AUDIO
  [ ] ID 2  SUBTITLES

Folder B
  [ ] ID 0  VIDEO
  [x] ID 1  AUDIO
  [ ] ID 2  SUBTITLES
```

Each resulting pair therefore contains:

```text
VIDEO from Folder A, ID 0
AUDIO from Folder A, ID 1
AUDIO from Folder B, ID 1
```

The application reads the track list with `mkvmerge -J` from the **first MKV file in each folder**. It assumes that the remaining files in that folder use the same track ID layout — this tool is specifically intended for that kind of batch workflow.

## Features

- two independent input folders,
- automatic file numbering 1, 2, 3... with manual editing,
- select/deselect individual files,
- automatic track detection from the first MKV,
- displays track type, ID, codec, language, name and basic track parameters,
- independent track selection for Folder A and Folder B,
- presets: All tracks / Video + audio / Video only / Audio only,
- pairing files by matching custom numbers,
- separate output file for each pair,
- optional mode that muxes all selected inputs into one MKV,
- no re-encoding.

## Requirements

1. Python 3.10+
2. MKVToolNix
3. Python dependency:

```powershell
pip install -r requirements.txt
```

## Run

```powershell
python mkv_pair_muxer.py
```

The application tries to locate `mkvmerge.exe` automatically, for example:

```text
C:\Program Files\MKVToolNix\mkvmerge.exe
```

If it is not found, use the **Select mkvmerge** button.

## How track selection works

For each input, the application generates separate `mkvmerge` options. For example, Folder A may use:

```text
--video-tracks 0 --audio-tracks 1 --no-subtitles
```

while Folder B may use:

```text
--no-video --audio-tracks 1 --no-subtitles
```

This prevents video from the second MKV from being added to the output when you selected only its audio track.

## Important

This is muxing, not concatenation. Tracks from the paired input files are placed in the same MKV container without re-encoding.
