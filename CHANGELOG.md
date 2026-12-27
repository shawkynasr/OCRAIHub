# Changelog

## 3.3.0 (stable)

* Switch between English, Simplified Chinese and Arabic. Arabic mirrors the controls while keeping technical fields left to right. The Arabic language and appearance selectors have extra space for letters below the baseline, with a macOS adjustment for the appearance label.
* Choose System, Light or Dark appearance. The app remembers your language and appearance and includes a new icon.
* Gemini settings use model IDs. Test Connection checks the selected model. Try a sample image to verify extraction.
* Review warnings in Details and Issues. Provider error bodies stay out of saved documents. Automatic saves protect existing files and report partial failures.
* When exporting settings for sharing, choose No to omit credentials and review any custom paths and prompts.

## 3.3.0-rc.8 (candidate)

* Added Arabic with mirrored controls and left-to-right technical fields. Switching languages preserves prompts and results.
* Added an original OCRAIHub icon for the application window, Windows executable and macOS bundle.
* Extended the language checks to Arabic and verified that the application can load its icon.

## 3.3.0-rc.7 (candidate)

* Switch between English and Simplified Chinese while idle. OCRAIHub remembers the selection. Prompts, recognized text and existing log entries remain intact.
* Gemini defaults to gemini-3.5-flash-lite. The selector also offers gemini-3.1-flash-lite and gemini-3.8-flash, with a link to Google's pricing. Test Connection checks the selected model's metadata. A real OCR job is still needed to test generation.
* Settings store model IDs. Imports resolve old positions using the rc6 list and ask for a new selection if the model is unavailable.
* Errors and warnings appear in Details and Issues. Failed batches add no error text to documents. Truncated Gemini text is kept with an issue. A stop during the last batch remains a cancellation even if saving fails.
* Automatic saves try a numbered filename if another file appears during OCR. The original file is preserved.
* Release builds include both catalogs and check language switching before uploading artifacts. Added bilingual snapshots and regression tests.

## 3.3.0-rc.6 (candidate)

* OCR failures now use controlled messages across images, native PDFs and rendered pages. The app omits provider error bodies and free-text exception messages. Review local file names, paths and job IDs before sharing logs.
* A settings export without credentials excludes authenticated proxy and endpoint URLs and URLs containing a query or fragment. Per-job proxy configuration leaves environment variables intact. Requests and Gemini now include SOCKS transport dependencies.
* TextIn checks the same success codes and Markdown types for the test and the worker. A blank test image is allowed. An empty OCR result generates an issue. Gemini and TextIn avoid automatically repeating ambiguous submissions.
* Baidu has one three-attempt budget. Conflicting job information and server failures stop automatic submission. Check the dashboard before rerunning an uncertain job.
* Markdown and Word autosaves stage each format separately. If the destination appears during OCR, the app keeps it unchanged. Failed autosaves cancel automatic closure and protect the displayed results on close, Clear and starting another run. Use Save to recover the combined output.
* Added 18 offline regression tests. Updated three existing assertions to expect private provider text and exception URLs to be absent. CI runs all five scripts.
* Source is based on rc5. The separate English string extraction branch is excluded.

## 3.3.0-rc5
* **Closing:** closing a window that never ran a job no longer raises an error. (Since rc2, `closeEvent` looked at Qt's built-in `thread()` method instead of the job thread; the tests always started a job first, so it went unnoticed.)
* **Logging:** an authenticated proxy's user and password never reach Details ("Using the configured proxy" is logged instead). For Test Connection, failed replies show only the HTTP status, provider code tokens and field names. The corresponding fix for OCR jobs arrived in rc6. The Gemini key travels in the `x-goog-api-key` header, not in the URL. Every log line is scrubbed at one point (API keys, secret codes, `user:password@` in URLs, `key=`/`token=` parameters).
* Tests: 24 GUI tests (79 in total).

## 3.3.0-rc4
* **Connection-test log:** it no longer copies any part of a reply body. A failed reply shows only short provider message fields (for example `message=...`), and an unexpected success reply shows only its field names. API keys and secret codes are removed from every line, including connection-error messages (the Gemini test puts the key in the URL).
* **TextIn:** `markdown` must be a string (an empty string is fine: the probe is a blank image); `null`, `{}` and numbers no longer pass.
* Tests: 19 GUI tests (74 in total).

## 3.3.0-rc3
* **Closing:** if the job ends while the "OCR is still running" question is open, answering Yes now closes the window (before, it stayed open with nothing left to wait for).
* **TextIn test:** "verified" now requires a reply this app can read (`data.markdown` or `result.markdown`, and a success code when one is present); `{"data": {}}` and similar no longer pass. The log lists the reply's field names (never its content) so a real success reply can be checked and the rule tightened further.
* Tests: 18 GUI tests (73 in total).

## 3.3.0-rc2
* **Connection test:** a bare HTTP 200 no longer counts as "verified". Gemini must return a model description, TextIn a successful JSON result, MinerU a success code. The test now runs in a background thread (the window stays responsive), and a result that arrives after you changed the key, proxy, URL or engine is ignored.
* **Issues:** the "N issues" button reopens the list of problems, and the same list is written into Details.
* **Status line:** the text is shortened with "…" (full text in the tooltip) instead of being cut off, and the numbers come first ("2 of 3 batches processed · 00:42 · file.pdf").
* **Closing during OCR:** asks first; if confirmed, the job is stopped and the window closes when the current request ends (a running thread is never destroyed under the app).
* Tests: 17 GUI tests (72 in total).

## 3.3.0 (release candidate 1)
* **New layout:** settings are grouped into Engine, Files and Options; the left column scrolls while Start OCR / Stop stay pinned; the page range sits next to the files; credentials, proxy and the model collapse under "Edit connection" once a test succeeds; the log is behind "Details" with an issues indicator.
* **Appearance:** System / Light / Dark (follows the operating system, remembered between runs). One stylesheet in `theme.py`; no new dependencies.
* **Honest status:** the connection chip says "Not configured", "Configured", "Testing…", "Connection verified" or "Test failed" (a change to the engine, credentials, proxy or URL clears "verified"); the progress bar counts batches that are actually processed and goes indeterminate when the length is unknown; settings are disabled while a job runs; Stop shows "Stopping…".
* **Fixes:** re-ticking "All pages" now disables From/To again; "Charts & Figures" and "Salt & Pepper" no longer lose their ampersand; stray `**` removed from a label; a Baidu "queue full" answer during Test no longer leaves "Testing…" on screen; the window no longer crashes at shutdown (two `connect(lambda ...)` calls kept it alive).
* Emoji removed from labels; long explanations moved to tooltips; short file counts ("24 images", "2 PDFs").
* Tests: `tests/test_gui_v33.py` added (11 GUI tests); CI runs it with the other three scripts.
* Not in this release: Arabic and Chinese interface languages (the window is still pinned left-to-right); they come next, with all strings moved into locale files.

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
