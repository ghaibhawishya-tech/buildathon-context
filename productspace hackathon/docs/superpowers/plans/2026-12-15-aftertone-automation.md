# Aftertone personal automation implementation plan

**Goal**

Turn a shared, authorized recording or live feed into up to five distinct captioned shorts and optionally upload them to the connected YouTube channel.

**Architecture**

The studio saves jobs to its SQLite volume and a single background worker processes them. Source files are staged on the worker until rendering completes. Uploads use per-clip resumable sessions and preserve confirmed video IDs. The studio displays job progress and plays finished clips in place.

**Global constraints**

Use an operator-approved HTTPS source host, owner-only access, original audio, and private YouTube uploads by default. Keep media processing on the worker, stay within 512 MiB per input and three hours per recording, and bound a live capture to 3–15 minutes. Keep the existing manual editor and schedule usable.

## Work

- [x] Add the durable queue, optional chat and subtitles, and non-overlapping moment selection. Verify the queue survives a restart and finishes a captioned fixture.
- [x] Render speaker and gameplay portraits, preserve kinetic captions, and verify output dimensions.
- [x] Bind each job to the connected channel credentials at submission. Persist the YouTube transfer session and test an interruption, resumable offset, and an expired session.
- [x] Add studio controls for authorized link submission, framing, live capture, explicit upload consent, status, and output playback.
- [x] Document supported inputs and failure modes and validate a direct HTTPS recording in desktop and mobile Chromium.
- [x] Build and run the studio container and verify Compose startup and Caddy configuration on hosted ARM64 and x64 Linux runners.
- [ ] Deploy to the target VM and exercise a real private YouTube upload using the owner’s authorized channel.

## Review cases

Thin transcripts produce fewer distinct clips. An unsupported link is rejected before the worker fetches it. Long recordings fail with an actionable message. An interrupted upload resumes its saved session. A changed Google account never receives a job queued against the previous credential.
