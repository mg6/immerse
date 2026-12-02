# immerse

## Frontend

- a webpage available under localhost:8787 (port configurable with IMMERSE_PORT env)

## Backend Workings

### Overview

- immerse is a Flask app in Python
- the server is run with `immerse` script
- all data is stored under `XDG_DATA_HOME/immerse`
- any generated or downloaded output is stored in `XDG_CACHE_HOME/immerse`

### Inspecting Current Media

- read current media url and position from mpris metadata

### Showing Transcripts

- show media transcript like lyrics to a song, highlight current sentence
- if it is a YouTube video playing, download transcript via yt-dlp to cache
