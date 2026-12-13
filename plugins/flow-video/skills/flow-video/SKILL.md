---
name: flow-video
description: Make an AI-generated live-action or cinematic video from one sentence with Google Flow (Omni) on the user's own Google AI subscription — storyboard, keyframes, generation in the user's signed-in Chrome, QC, 1080p assembly. Use when the user asks to make/generate/produce a video, clip, short film or ad with filmed-looking footage, or mentions Flow, Omni or 做视频/出片. Not for motion graphics, animated slides or HTML animation (HyperFrames).
---

# Flow Video

Tools come from the `flow-video` MCP server; Flow is driven in the user's existing signed-in Chrome through the Claude in Chrome browser tools (javascript tool + file upload). Subscription credits only — the paid API channel is used only after the user approves a quote in chat.

## First use on a machine
1. `doctor()` — fixes ffmpeg automatically; relay any `next_steps` to the user in plain words.
2. Open `https://flow.google.com/` in the browser tool, run `flow_js('whoami')`. Not signed in → ask the user to sign in to Flow in Chrome once.
3. The first `save` makes Chrome ask “allow access to local network” → tell the user to click **Allow** once.

## Workflow
1. **Storyboard (you):** style bible (look, palette, lens, light; recurring subjects as one fixed sentence repeated verbatim) + shots of 10 s each by default, up to 15 s where a shot needs the time (from 11 s a second costs twice the credits; fine when the shot needs it), each with one main action, explicit camera, subject position/scale and light.
   End every prompt with “one continuous single take, no cuts”. Keep signage/text wide or out of focus. No on-screen text.
   Recurring subjects (aircraft, characters, vehicles): one fixed descriptor sentence plus a keyframe per shot; text-only shots drift between takes. Omni otherwise often cuts at ~3 s and ~6 s, hence the single-take line.
2. `job_create(title, shots)` — the folder is created in the current working folder.
3. **Keyframes:** `keyframe(job, shot_id, prompt)` per shot (ChatGPT via Codex; ~1 min each). Review them together; redo only weak ones. No Codex → skip keyframes.
4. **Credits:** open the Flow credits page and run `flow_js('credits')`. Omni Flash 1.2 at 720p: 3 credits/s up to 10 s (10 s = 30), 6/s for seconds 11–15 (15 s = 60); the 1080p upscale is free up to 10 s, then 1 credit for each second over 10 (15 s = 5); the 4K upscale (Ultra only) is 50–75 per clip and is taken only when the user asks. Flow shows the exact cost before generating. Not enough for every shot plus retries → stop and tell the user.
5. **Generate** in a Flow project tab (new project: on flow.google.com click **New project** with a real click from the browser tool — script clicks are ignored there). `flow_js('settings')` once (newest Omni, 10 s, 16:9), and again with `duration=` (3–15) before a shot of another length; it returns the length and the cost Flow shows. Per shot: with keyframe → `flow_js('prep_upload')`, upload the PNG to the captured `type=file` input (file must sit in the working folder, e.g. the job's keyframes), `flow_js('use_frame', filename=…)` (returns `attached:'auto'` when Flow already attached it); then `flow_js('submit', prompt=…)`.
   Before `submit`, make sure `use_frame` reported the keyframe attached; a submit without it makes a text-only clip and spends the credits. Submit one shot, let it start, then the next: a quick scripted burst of submissions has drawn Flow's "unusual activity" block, after which it refuses manual retries too. If that message appears, stop using Flow for this session, tell the user, and take another route for the remaining shots; never try to get around it.
   Poll `flow_js('status')` every ~20 s (every browser JS call must finish in < 40 s). Progress frozen > 60 s → reload the tab. Failed tile → its refresh button once. Content refusals → report; never try to slip past them.
6. **Save:** `flow_js('save', match=<label or prompt prefix>, job=…, shot_id=…)` — Flow's 1080p upscale goes straight into `job/clips` (free to 10 s; for a longer clip `save` pays its 1-5 credits and reports them as `upscale_credits`). `pending` → `flow_js('save_finish')` every ~20 s. One save at a time. `fallback` → `collect(job, items)`.
7. **Review:** `review(job)` → look at `review/sheet.jpg` + flags. A clip whose first frame does not match its keyframe did not use it: that is a failed generation, not a take. Score each shot 1–5: prompt match, deformation/clipping through scenery, garbled text, subject identity vs keyframe/neighbours, motion. ≤ 2 → retry with a sharper prompt (max 2 retries, keep the best). `in_shot_cuts` → use `suggest_trim` or retry.
8. **Continuity:** `seams(job, order)`; set trims to drop weak heads/tails.
9. **Assemble:** `assemble(job, order, trims)` → check `review/final_sheet.jpg`; one revision round if needed. Report the file path and credits used.

Defaults: newest Omni, 10 s a shot (up to 15 s where a shot needs it), 16:9 (9:16 on request), Flow 1080p, no title card or watermark, fully automatic.
