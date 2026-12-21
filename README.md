# PoliticsUnfiltered V2

The newsroom discovers and renders image posts. The existing reels worker cuts local video and supplies draft clips. Both paths use the same durable revision review and delivery queue.

## Automatic publishing and recovery

- The automatic lane accepts new candidates only. Existing drafts, deliveries and audit records remain available. Legacy approval URLs return HTTP 410. Gmail is outside the automatic workflow.
- PIB discovery runs every 15 minutes while automation is enabled. New items use a verified English PIB release and a source-bound caption template. Failed validation records a hold. YouTube listings are discovery leads.
- Reels must match a video in the local YouTube discovery index from the registered channel ID for `@Babakikharikhoti` or `@ganeshtorsekar2131`. Creator credit must include the matching handle. Automatic reel submission starts paused while the PIB image schedule continues. Verify the first reel on both platforms before enabling the reel gate.
- A new reel needs a private `output/footage-rights/<MP4 SHA-256>.json` record and a supporting TXT or PDF in that directory. The record includes `sha256`, `basis` (`original`, `written_permission`, or `licensed`), `holder`, `documentation`, `documentation_sha256`, `platforms` (`facebook` and `instagram`), `original_url`, and `reporting_url` when the original URL is separate from the PIB source. Supply `credit` when the license requires credit and `expires_on` for time-limited rights. The caption must match the verified PIB template and the recorded credit.
- Facebook and Instagram share a cap of three content items per India calendar day. A cross-post counts once that day, and each platform delivery is tracked independently. The delivery window is 09:00–21:00 IST, with no urgent override. Excess work waits for the next window and is checked again for freshness.
- Keep the existing `output` and `public_media` mounts. Restart only the newsroom with `docker compose up -d --no-deps politicsunfiltered-v2`. Check authenticated `GET /admin/status`. To pause new dispatches, use authenticated `POST /admin/automation/pause`. An already-started request may finish. For an additional startup safeguard keep `PU_BUFFER_DELIVERY_ENABLED=false`.
- For controlled activation, stage new PIB releases with authenticated `POST /jobs/discover`. Enable the Buffer delivery switch and call authenticated `POST /admin/automation/enable`. It checks the PIB feed, revalidates a new image and reel, verifies both configured destinations, and completes Buffer's file-upload preflight for both files before enabling the persistent gate. The automation starts paused on a fresh database.
- After an uncertain Buffer create, the worker reconciles using channel, caption, and uploaded asset IDs. If the result remains uncertain, inspect Buffer and use authenticated `POST /admin/recovery/<code>` for eligible read-only checks or requests known to have failed before creation. A missing match never leads to an automatic repeat create.

Run the network-isolated tests with `python -m unittest discover -s tests -v` in an environment with the project dependencies and FFmpeg.

## YouTube reel review from a local file

The reel add-on uses `process_video` in the sibling `ai-reels-starter/backend/worker/tasks.py` project. It uses the existing reels API, Celery worker, and Redis. Manual cuts and selected Gemini suggestions use the same FFmpeg renderer.

Set `REELS_API_URL` in the newsroom environment to the reels API address reachable from the newsroom container (typically `http://host.docker.internal:8000` on Docker Desktop). Set `REELS_API_KEY` to the reels service's `API_KEY`. Apply the settings to the newsroom service before using the routes.

1. Upload the local file to the existing worker API. For manual mode, include both timestamps in seconds relative to the local file. The clip must be 15–60 seconds long and end within the file.

   ```sh
   curl --fail-with-body http://localhost:8000/videos \
     -H "X-API-Key: $REELS_API_KEY" \
     -F "file=@/path/to/local-video.mp4" -F "start=4" -F "end=20"
   ```

2. Poll `GET http://localhost:8000/jobs/<task_id>` with the same header until the job reports `SUCCESS`. Import the first clip in the returned manifest with the original YouTube URL for attribution.

   ```sh
   curl --fail-with-body http://localhost:8020/admin/reels \
     -H "X-Admin-Key: $ADMIN_KEY" -H 'Content-Type: application/json' \
     --data '{"task_id":"TASK_ID","source_url":"https://www.youtube.com/watch?v=VIDEO_ID","clip_number":1}'
   ```

3. Use the admin header with `GET /admin/reels/<task_id>/1` to check the draft and `GET /admin/reels/<task_id>/1/preview` to retrieve the MP4. Retain the worker output for import and recovery. Importing the same task and clip again returns the existing newsroom record. A new reel enters automatic eligibility checks after import.

### Suggest clips with Gemini

Run the CLI with Python 3.11 or later, the project's Python dependencies, and `ffprobe` on your path. Supply the newsroom's existing `GEMINI_API_KEY` and `GEMINI_MODEL` in the CLI environment. Suggestions send the local video to Gemini. The CLI prints numbered suggestions with timestamps, titles, and reasons, and filters out cuts that exceed the local file duration or fall outside the 15–60 second window.

```sh
python -m app.reel_cli suggest /path/to/local-video.mp4 --output suggestions.json
```

After reviewing the list, set `REELS_API_URL` to the worker API address reachable from the CLI (for example, `http://localhost:8000`) and `REELS_API_KEY` to the worker API key. Queue one displayed suggestion by number. The CLI verifies the file hash and rechecks timing before sending the cut to the worker.

```sh
python -m app.reel_cli queue /path/to/local-video.mp4 --suggestions suggestions.json --pick 1
```

To cut manually, use `queue /path/to/local-video.mp4 --start 4 --end 20`. Both forms of `queue` work without AI credentials. After the worker finishes, use the same import and preview endpoints above with the original YouTube URL.

### Update a new reel

Use `PATCH /admin/reels/<task_id>/<clip_number>` with `{"caption":"New caption"}` to revise the caption or `{"clip":{"task_id":"REPLACEMENT_TASK_ID","clip_number":1}}` to select a replacement. A new caption or file must pass eligibility checks again. A replacement file requires rights evidence for its own hash. Gmail review endpoints and the legacy direct reel adapter are disabled in the automatic lane.

### YouTube discovery

Run `python -m app.youtube_discovery` to list newly discovered links for `@Babakikharikhoti` and `@ganeshtorsekar2131`. It uses the registered channel IDs, reads YouTube metadata only, and records each video ID once in `output/youtube-discovery.db`. On the first run, the current listings are new to the database. The command flags every result as unverified for reuse.

For a livestream, wait for the broadcast to end. Use its completed replay or a creator-supplied recording. Skip the reel when neither is available.

For a reel made from original visuals, the admin import can set `"source_kind":"original"` and supply its reporting source as `source_url`. Keep the original local file and credit the creator in the review. The default import continues to use YouTube attribution.
