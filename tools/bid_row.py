#!/usr/bin/env python3
"""
Reusable: assemble and push a bid row to the proposal tracking Sheet.
====================================================================
Extracted from `whatsapp-automation-business/operations/push_proposal.py`, which hardcoded
one job and hard-required a `vsl-script.txt`. Two later bids had no Loom at all, so the
"read the VSL or die" assumption was a per-bid detail sitting in shared-shaped code.

PLOT Rule: logic that applies to more than one workflow lives in `tools/`. Per-bid
`operations/push_proposal.py` files should now be thin — a title, a folder, and a call.

Reuses `execution/generate_proposal.py` for the apply-URL construction, the infographic
encoder, and the Sheets push with its local `.tmp/` fallback.
"""

import os
import sys
import datetime
from typing import Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Upwork/
sys.path.insert(0, os.path.join(_ROOT, "execution"))

import generate_proposal as gp  # noqa: E402  (path must be set first)


def read_submission(submission_dir: str, filename: str, required: bool = True) -> str:
    """Read a ready-to-paste submission file.

    Missing/empty is fatal when `required`, otherwise it yields "" — a bid with no Loom is
    a legitimate bid, not a broken one.
    """
    path = os.path.join(submission_dir, filename)
    if not os.path.exists(path):
        if required:
            raise FileNotFoundError(f"Missing submission file: {path}")
        return ""
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read().strip()
    if not text and required:
        raise ValueError(f"Submission file is empty: {path}")
    return text


def build_row(
    job_title: str,
    submission_dir: str,
    job_url: str = "",
    solution_key: Optional[str] = None,
    status: str = "Not Applied",
    cover_letter_file: str = "cover-letter.txt",
    vsl_file: Optional[str] = "vsl-script.txt",
) -> dict:
    """Assemble one tracking row from a bid's submission folder.

    `solution_key` is optional: it only drives the infographic diagram. Bids that never
    produced one leave the cell blank rather than shipping a diagram that doesn't match
    the pitch. `vsl_file=None` means this bid has no Loom by design.
    """
    cover_letter = read_submission(submission_dir, cover_letter_file, required=True)
    vsl_script = read_submission(submission_dir, vsl_file, required=False) if vsl_file else ""

    # Upwork's cover-letter field caps at 5000 CHARACTERS (not bytes — accented Spanish and
    # em dashes make `wc -c` overcount). Fail here rather than at paste time.
    if len(cover_letter) > 5000:
        raise ValueError(
            f"Cover letter is {len(cover_letter)} chars; Upwork caps at 5000. Trim before pushing."
        )
    if "[LOOM LINK]" in cover_letter:
        print("  [warn] Cover letter still has the [LOOM LINK] placeholder — paste the real URL.")

    infographic_url = ""
    if solution_key:
        infographic_url = gp.generate_infographic_mermaid(gp.SOLUTIONS[solution_key]["mermaid"])

    job_id = ""
    if job_url:
        match = gp.JOB_ID_RE.search(job_url)
        if match:
            job_id = match.group(1)

    return {
        "title": job_title,
        "apply_url": gp.build_apply_url(job_id, job_url),
        "cover_letter": cover_letter,
        "vsl_script": vsl_script,
        "infographic_url": infographic_url,
        "status": status,
        "date": datetime.date.today().isoformat(),
    }


def _worksheet():
    """Open the tracking worksheet. Raises if Sheets isn't reachable."""
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_file(gp.CREDENTIALS_PATH, scopes=[
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"])
    return gspread.authorize(creds).open_by_key(gp.GOOGLE_SHEET_ID).worksheet(gp.GOOGLE_WORKSHEET)


def find_row(job_title: str) -> int:
    """1-indexed sheet row for this job title, or 0 if absent. Never raises."""
    try:
        for i, r in enumerate(_worksheet().get_all_values(), start=1):
            if r and r[0].strip() == job_title:
                return i
    except Exception as exc:  # noqa: BLE001 — a lookup failure must not block the push
        print(f"  [warn] Could not read the Sheet ({type(exc).__name__}); treating as new row.")
    return 0


def upsert_bid(job_title: str, submission_dir: str, **kwargs) -> bool:
    """Append this bid's row, or rewrite it in place if the title is already tracked.

    Re-running after an edit — adding a Loom, filling in the apply URL, changing status —
    updates the existing row instead of leaving a stale duplicate behind.
    """
    row = build_row(job_title, submission_dir, **kwargs)

    print(f"  Job:          {job_title}")
    print(f"  Cover letter: {len(row['cover_letter'])} chars")
    print(f"  VSL:          {str(len(row['vsl_script'])) + ' chars' if row['vsl_script'] else 'none'}")
    print(f"  Apply URL:    {row['apply_url'] or '(none — pass the job URL to fill it in)'}")

    existing = find_row(job_title)
    if existing > 1:
        try:
            values = [[row["title"], row["apply_url"], row["cover_letter"], row["vsl_script"],
                       row["infographic_url"], row["status"], row["date"]]]
            _worksheet().update(
                values=values,
                range_name=f"A{existing}:G{existing}",
                value_input_option="USER_ENTERED",
            )
            print(f"  Sheets:       updated row {existing} in place")
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] In-place update failed ({type(exc).__name__}: {exc}); appending instead.")

    pushed = gp.push_to_sheets(row)
    print("  Sheets:       appended" if pushed else "  Sheets:       fell back to local .tmp/")
    return pushed
