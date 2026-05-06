# Facebook Page scan design

## Goal

Let a logged-in Facebook account profile discover the Pages it can upload to and create separate Page upload targets. The personal account remains a login identity and is never selectable as an upload target.

## UI

In `BrowserIdentityEditorPage`, Facebook login identities show a **Facebook Pages** panel. The panel has a **Scan Pages** action, shows discovered Page candidates, and lets the user create one upload target per Page. Each created target appears in the existing Facebook Pages list and can be verified with the existing Page readiness action.

## Backend

Add an endpoint under `/api/profiles/browser/{profile_id}/facebook-pages/scan`. It uses the existing profile path/devtools port conventions and requires the selected profile to be Facebook. The scan reads the currently open Chromium session through DevTools, evaluates page DOM links for Facebook Page candidates, normalizes candidates into `page_id`, `page_name`, `page_url`, and `page_target`, and returns them without creating profiles.

Create Page targets through the existing browser profile create/update path, using the already-supported fields: `facebook_role`, `parent_profile_id`, `page_id`, `page_name`, `page_url`, and `page_target`.

## Data flow

1. User opens the Facebook account profile and logs in.
2. User clicks **Scan Pages**.
3. Backend connects to the profile DevTools port and extracts Page candidates from Facebook DOM links.
4. UI displays candidates and creates Page upload profiles for selected candidates.
5. Dashboard and Upload Queue continue to hide `facebook_role: login` and only allow ready Page profiles.

## Error handling

If Chrome is not open, DevTools is unavailable, the profile is not Facebook, or no Pages are found, the UI shows a clear message telling the user to open the account profile and visit the Facebook Pages/switcher area before scanning again.

## Testing

Backend tests cover unsupported profile, unavailable scan result normalization, and returned candidate shape. Frontend tests cover the scan button, candidate rendering, and create-target payload containing Page metadata.
