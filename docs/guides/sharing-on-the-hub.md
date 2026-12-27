# Sharing on the Hugging Face Hub

`simula push` uploads a finished run to the [Hugging Face Hub](https://huggingface.co/datasets) as a
dataset, with a dataset card that says how it was made.

```bash
pip install "simula-gen[hub]"
echo 'HF_TOKEN=hf_...' >> .env          # or run `hf auth login` once
simula push my_dataset.yaml --repo your-name/my-dataset --dry-run   # look at the card first
simula push my_dataset.yaml --repo your-name/my-dataset --license mit
```

The token needs write access. Like the provider key, it is read from `.env` in the directory you run
from; without it, `simula push` uses the session saved by `hf auth login`.

## What is uploaded

| File on the Hub | From |
|---|---|
| `README.md` | The dataset card, written by `push`. |
| `data/train.jsonl` | `dataset.evaluated.jsonl` when `evaluate` has run, else `dataset.final.jsonl`. Rows keep their lineage (see [Artifacts](../reference/artifacts.md#dataset-rows)). |
| `taxonomy.json`, `strategies.json` | The plan the records were sampled from. |
| `eval_report.json` | The evaluation report, when there is one. |
| `simula.yaml` | The config the run used, so others can rerun it. It names the env var that holds your provider key, never the key itself. |

`llm_calls.jsonl`, `run_state.json`, `dataset.raw.jsonl` and `dataset.accepted.jsonl` stay on your
machine. `--dry-run` writes exactly what would be uploaded to `hub/` in the output directory, so you
can read the card and the files before anything leaves your machine.

:::{warning}
The card quotes your dataset description, `simula.yaml` holds the whole config, and the dataset
holds every generated record with its meta-prompt and critic verdicts. Read the dry run before pushing, and add `--private` for anything
that should not be public.
:::

## The card

The card's metadata carries four tags: `simula-gen`, `simula`, `simula-gen-<version>` and `synthetic`.
`simula-gen` is the library tag: every dataset made with Simula can be found at
[huggingface.co/datasets?other=simula-gen](https://huggingface.co/datasets?other=simula-gen). The card
opens with a "Built with Simula" badge, lists the models per role, the record count, the factors of
variation and what evaluation removed, shows how to rerun the config, and shows how to load the dataset:

```python
from datasets import load_dataset

ds = load_dataset("your-name/my-dataset", split="train")
```

Edit the card on the Hub afterwards if you want to add more; a later `push` replaces it.

If you upload a Simula dataset some other way, add the `simula-gen` tag to its card's metadata and this
badge to its text:

```markdown
[![Built with Simula](https://img.shields.io/badge/built%20with-Simula-1f6feb)](https://github.com/Mercity-AI/Simula)
```

## Records with changing fields

The Hub's dataset viewer infers one column type per field. If a field holds a string in some records
and a number in others, or records carry different nested keys, the viewer may not render them. The file
itself is unchanged JSONL.
