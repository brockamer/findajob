# Learning-loop eval: made-up data

Everything in this folder is made up: the candidate, the companies, the cities and every job. No real person, employer or town appears here.

- `templates.yaml` is the hand-written source: company and city names, the job-description parts, the families of job titles (each with a base title, its segment and its history) and the `title_variants` rules that turn a base title into the distinct titles a family's jobs carry. Its `candidate` line is the one phrase the results page quotes for the made-up candidate.
- `jobs.jsonl` holds the 1,520 scored jobs (190 families of 8) with their labels, split and drawn outcomes. The titles vary within a family (over 500 distinct strings), while the history is stated against each family's base title. Generated.
- `history.json` holds the separate scripted history of rejections, advances and outcomes, with a fixed `now`. Generated.
- `base/` is the fixture profile and config the harness copies into a scratch base. It has no spend ceiling and no secrets.
- `hint_block.txt` is the rendered feedback hint the harness gives the AI in one of its passes, built from the scripted history. Generated; `--check` covers it.

To regenerate, run `python -m findajob.evals.made_up_data` from a checkout, then `python -m findajob.evals.made_up_data --check`. The check exits 0 only when the tracked files match `templates.yaml`.

The results are rendered to `docs/evals.md`. Editing `templates.yaml` so that the generated jobs or history change also changes the data hash, so it needs a fresh paid run. The `candidate` line alone does not: the generator ignores it. Each results file carries the phrase it was written with; a replay takes the phrase from the current `templates.yaml`.
