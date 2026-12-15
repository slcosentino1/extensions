<!-- Keep this PR as draft until it is ready for review. -->

<!-- AI/LLM agents:
Do not edit the HUMAN section.
-->

HUMAN:

<!--
Human author: please replace this comment with a short note (at least 20 visible
characters) before marking ready for review.
AI agents: you must not edit this section.
-->

---

AGENT:
<!-- AI/LLM agents:
In the AGENT section and the template fields below, provide evidence that the
code runs properly end-to-end. Just running unit tests is NOT sufficient. Explain
exactly what command you ran and include logs, screenshots, or reproduction notes.
-->

## Why

<!-- Describe problem, motivation, etc.-->

## Summary

<!-- 1-3 bullets describing what changed. -->
-

## Issue Number
<!-- Required if there is a relevant issue to this PR. -->

## How to Test

<!--
Required. Share the steps for the reviewer to be able to test your PR. e.g. You can test by running `npm install` then `npm build dev`.

If you could not test this, say why.
-->

## Video/Screenshots

<!--
Provide a video or screenshots of testing your PR. e.g. you added a new feature to the gui, show us the video of you testing it successfully.

-->

## Notes

<!-- Optional: migrations, config changes, rollout concerns, follow-ups, or anything reviewers should know. -->

## Automation bundle impact

- [ ] No files referenced by an Automation bundle manifest changed.
- [ ] A packaged file changed: I bumped the matching bundle version, inspected the new archive, and updated relevant source documentation.
- [ ] An SDK or Automation runtime dependency/contract changed: I identified affected bundles and documented any required consumer update.
- [ ] This is a source-only change; after publication and assignment, I will record the upload, hash, and Automation readback. If already deployed, that record is included in this PR.

This checklist is manual today. Automatic bundle-change detection and merge blocking are future work.
