# DZ Agent Media API — change log

## Work branch
- Branch: `dzagent/media-api-hardening`
- Review PR: https://github.com/Nadirinfograph23/API-For-Media-Downloading/pull/1
- Production/default branch: `master` (left unchanged)
- Deployment: none
- DZ Agent integration: none

## Changes in this branch
- Require `API_SECRET`; accept it only through the `x-api-secret` header.
- Protect every registered API route centrally; keep `/` as a minimal public health check.
- Validate incoming URLs as HTTPS and restrict hosts by platform.
- Validate Pinterest/TikTok short-link redirects before following them.
- Keep temporary files available until streamed responses close; clean temporary directories on failed downloads.
- Restore normal TLS certificate verification in yt-dlp.
- Add public Facebook metadata, MP4, and MP3 endpoints.
- Add unit tests and a GitHub Actions workflow.

## Platform scope
- Existing: YouTube, Instagram, TikTok, Pinterest.
- Added: Facebook public video links.
- Other yt-dlp sites are not automatically exposed. Add a platform only after host validation, endpoint review, and public-link tests.

## Required deployment setting
- Set a strong random `API_SECRET` in the hosting provider's secret/environment settings.
- Never expose it in frontend code, query strings, source files, or logs.
- Do not add personal browser cookies. The service is intended for public media.

## Validation status
- Unit tests passed on the full implementation commit (`a4bd155dd780fe2d05a665812ee65ffc7602eee1`) in GitHub Actions.
- The tested job completed successfully, including dependency installation and `python -m unittest discover -s tests -v`.
- Real media download tests against each platform are still required; no platform is declared production-verified yet.

## Rollback
- Do not merge this PR to keep production unchanged.
- To discard this work, close PR #1 and leave `master` untouched.
- If the branch has already been merged later, revert the merge commit rather than manually deleting individual files.
