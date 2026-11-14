# Changelog

## 3.2.5
* Baidu: a submission answer that is not a JSON object, or has a null, empty or non-string job ID, is treated as uncertain and is never resubmitted.
* MinerU: a malformed batch-creation response is reported cleanly (no upload has happened, so nothing is processing).
* Docs: README describes the reliability behavior and the real limits of the timeout checks; CI runs all three test scripts and gates the builds on them.
* CI: a draft release is created only for `v*` tags and manual runs (a plain push to `main` still tests and builds). The old `v3.1.0` default and fallback are gone; a manually created tag is created at the commit that was built; tags containing `-rc` (for example `v3.2.5-rc.1`) are marked as pre-releases.
* Docs: the no-duplicate-submission behavior is scoped to Baidu and MinerU; Gemini and TextIn still use the general limited retry.
* README_CN.md and README_AR.md updated to match the English README.

## 3.2.4
* Baidu submission safety: HTTP 5xx, a missing or invalid job ID and an unexpected 200 answer are uncertain and not resubmitted. HTTP 429, a connect timeout and Baidu's queue-full code (10010) are retried a limited number of times.
* Polling: no status request starts at or after the deadline; request timeouts fit inside the remaining time and the 90 s no-valid-answer window.
* Downloads share one deadline across all retries and include the time to the first byte.
* Image links: only real `src` attributes and image references (including collapsed `![x][]`) are rewritten.

## 3.2.3
* Baidu and MinerU: after a job exists, no failure can trigger a resubmission (polling expiry, unreadable results, corrupt ZIP). Provider-reported failures are reported, not retried.
* MinerU uploads that time out ask the batch what it received and resend only to the same upload URL.
* Skipped items are reported with the source file name, the provider job ID and whether the job may still finish.
* Figure links: only image destinations are rewritten; prose, code and other attributes are untouched.
* Figure saving never follows symlinks and never overwrites; downloads and ZIP archives have size and entry limits.

## 3.2.2
* Timeouts on Baidu and MinerU requests; transient polling and download failures keep the same job.
* Safe figure names, no error pages saved as images, MinerU subfolders kept with links rewritten.
* TextIn standalone images are uploaded with an image file name.
* Native PDF mode respects the selected page range.
* The Baidu task selector is hidden (its value was never sent).

## 3.2.1
* Per-engine API keys; settings export asks before including credentials.
* Send cannot start a second job while one is running.
* Stop and errors still save completed batches; a failed Word save is reported.
* Outputs are never overwritten, and image results are saved next to the images.
* A Stop ends with "Stopped by user"; failures keep their error message; CSV fallback reports the real file.
* Cancelling the PDF picker keeps the current selection.
* CSV export without pandas (aligned separators and uneven rows handled); `opencv-python-headless`.
* `rtl_export`: invalid XML characters stripped; fenced code is left untouched in RTL Markdown.
