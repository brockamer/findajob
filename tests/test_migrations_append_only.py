"""#1176 — shipped migrations are append-only.

Every numbered migration file is pinned by the SHA-256 of its bytes. A change to a
file that has shipped fails here. To change the schema, add a new numbered file
(see ``src/findajob/migrations/README.md``). A comment-only edit is the one
exception: prove that ``sqlite_master`` is unchanged (README § Editing a comment in
a shipped file) and update the pin in the same commit.

``.gitattributes`` marks the files ``-text`` so a checkout never converts line
endings and changes the hash.
"""

from __future__ import annotations

import hashlib

from findajob.db.migrate import _list_migrations

_PINNED: dict[str, str] = {
    "0001_initial.sql": "63a680ade305b0a0e4f1716d9b8620340be02d906fe889d9e98a430f6ae5b2cd",
    "0002_background_tasks.sql": "914cb72c1b4252b7945263c81fe8ec4382b164312481a78c68740944cb3878bf",
    "0003_rejection_suggestions.sql": "bdd606fe28e7e626c42e29af135021799f8d50f5316775f95d9dda4b56533c00",
    "0004_notes_history.sql": "47f3381a924ea38d54e7e8e5614beddf54d009957c773ee9009f980b480e2b07",
    "0005_view_prefs.sql": "002976b380c3c75afa8f228b77fb277cc0f3331195e1d924cc7338d069ab91c8",
    "0006_rename_tester_keys_to_user.sql": "2ecaec5fba92612302b21b6d8d759c59a000574d59cbee5d34900a248dd53046",
    "0007_tuning_loop_phase1.sql": "8c77cf0bd5e516844c8e6a4074977b2bb3a86a0c6b2895992c21e739f8b85438",
    "0008_gemini_api_key.sql": "6f66c6db1617fdb2f18b1d2359a975458b0ae1fc93714aeca48b4dfeb8e14598",
    "0009_drop_gdrive_folder_url.sql": "93fb1a650ad19d9a1131dac5372237860439bfb96bcdee06457b3dc687061ece",
    "0010_drop_network_depth.sql": "31f38acafa25cac96a9d042ca624fdaadcc8981f58f5f5300def2edde7715cfa",
    "0011_filter_proposals.sql": "607fe6b04aab84695c62368f685895a667c8f626752765d0f52146558aca06fa",
    "0012_drop_recall_audit.sql": "556e797fc4339459a078e46f43196bac51b0398fe4db41563df526fd81c89f32",
    "0013_view_prefs_cols_ordered.sql": "272e166e8d96fa6dbac496880b6ef0637de7aa9e489341d007d3a607f9a676bc",
    "0014_rebuild_background_tasks.sql": "d95359988352f0948711605da419269c559c29fb92095ea62f193b29fb557ff5",
    "0015_rebuild_view_prefs.sql": "2c064da8584253ed36c64dd1ba62635c8507c1e32c02734cb439b87adfad0ea4",
    "0016_notes_history_job_id_text.sql": "e73eb1791d647e64ab69f3b1c643d9aa83c1549a45b3f6aeb89c3e5154153c6e",
    "0017_rebuild_jobs.sql": "11d624e08cd4d23412be6b24d7fc223b2f6078ef2e432cc216e58dec9b36c6a0",
    "0018_scorer_shadow_loop.sql": "580db89449cbc70635170fcdf520225254f91f88970b6ac4ff5577de72ba6d72",
    "0019_paused_status.sql": "672821a82ff1f96e30e90cc9a473403e2ba8a22e970097b1389d7b64a7a61eed",
    "0020_view_prefs_jobs.sql": "6c2ee8ea9c998a368020e6a8e8891ef8f50f3c5b7d4e7a9d26b3adaf252c8b97",
    "0021_gmail_credential_links.sql": "9c3becab2a5ea489e1567f08a6a4ab2f8217da4c83d524461858a08a67ef7714",
    "0022_archive_flag.sql": "406e8c67a37ff573b9cb02815b0fb97b95ecb1e37599d5f2468e1362013c15ac",
    "0023_jobs_company_title_index.sql": "a9f975d1350c7ab31ebbf2325685c2cd42dba5350e12276c2750ec414f3833df",
    "0024_jobs_posting_tidy.sql": "448a67eb4ac14f64dd7f9ae24036134df936d66ec303488ac887ea236ed9e831",
    "0025_rapidapi_quota.sql": "76f12ed9b86d2c768fba276a5d9696a2a78bf3e9760dfe37352a5e44a35c1065",
    "0026_linkedin_company_waits.sql": "7fb12bb0562b4980046b6e3425c46b09da4e4bc6187c3a8c44d4a74ceb2d0852",
    "0027_dead_boards.sql": "0ec4a66ab1befb545394b0b5ff74f11f2400c0c7167d6cdf1b84f0c0c7813407",
    "0028_title_rule_audit.sql": "f12c9232b9b5475168cf7af83882ab66fb1b3da0b967ca21e0598f01b937ec09",
    "0029_posting_checks.sql": "4b5e59cc8bc7f14710106e03544c7c498cb760bcee5b784cbf0319dc196ba6b9",
    "0030_next_steps_index.sql": "a14795be907fd56479f4ba6fbf862cac12fd129d0b45069068d2ab4f202b4927",
    "0031_prep_queue.sql": "6e80160242a6165d75504c629fe965ef519cd252573c4da54cc223702fd4b042",
    "0032_closed_jobs_indexes.sql": "0559033d39d6bdc1beec47511536ebd14887da749390c8ceb39900018e9b9afb",
    "0033_posted_again.sql": "d4faf473b8e2ad468f66d357cce832d96169e3736fcc666dfddd4d36101fe261",
    "0034_prep_queue_agreed.sql": "a0e4717f0a0c5d4164d88527957158d2d4d1ea3c73f04ece25f21b6f00835445",
    "0035_jobs_other_locations.sql": "82e72358c630a66d71604dcd36ebe0ad928981a99245609cc64524e681d75a96",
    "0036_jobs_posted_at.sql": "3765f105061a01a8c3c1292011359c9af32547ecfb3bcaa0088d82f259085e6a",
}

_HINT = (
    "shipped migrations are append-only — add a new numbered file "
    "(see src/findajob/migrations/README.md). A comment-only edit must leave "
    "sqlite_master unchanged and update this pin in the same commit."
)


def test_versions_have_no_duplicate_and_no_gap() -> None:
    """A second file with one number, or a skipped number, never runs on some databases (#1485)."""
    versions = [version for version, _, _ in _list_migrations()]
    assert versions == list(range(1, len(versions) + 1)), "migration numbers must run 1..n, one file each"


def test_every_migration_is_pinned() -> None:
    unpinned = [path.name for _, _, path in _list_migrations() if path.name not in _PINNED]
    assert not unpinned, f"{unpinned} not in _PINNED: add the new file's SHA-256 to this test. {_HINT}"


def test_every_pin_matches_a_file() -> None:
    present = {path.name for _, _, path in _list_migrations()}
    missing = sorted(set(_PINNED) - present)
    assert not missing, f"pinned migration files are missing or renamed: {missing}. {_HINT}"


def test_migration_hashes_match_pins() -> None:
    changed = [
        path.name
        for _, _, path in _list_migrations()
        if path.name in _PINNED and hashlib.sha256(path.read_bytes()).hexdigest() != _PINNED[path.name]
    ]
    assert not changed, f"{changed} changed after shipping: {_HINT}"
