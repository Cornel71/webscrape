#!/usr/bin/env python3
"""
autotrain_llama.py - one text file in, a continuously improving fine-tuned LLM out.

Append URLs to saved_links.txt (one per line, '#' = comment). On every run:

  1. SCRAPE   Every URL is fetched. GitHub repo / folder links are expanded to
              every .yml/.yaml/.py file (recursively). Pages whose content hash
              did not change since the last run are skipped; changed pages are
              re-processed; failed fetches are retried next time.
                - code files / code blocks -> "code" samples   (web_scrape.py)
                - page prose -> Q&A samples made by a local llama.cpp teacher
                  model served by llama.cpp (llama-server), answers
                  verified to be verbatim in the page (train_from_pages.py)
  2. TRAIN    New samples (plus a replay sample of old ones, to limit
              forgetting) continue training the existing LoRA adapter with
              Unsloth (fine_tune_qwen.py). The first run trains from the base
              model. `--full` retrains from scratch on everything.

Usage
  python autotrain_llama.py                   # one pass: scrape + train if needed
  python autotrain_llama.py --watch 300       # daemon: poll the links file every 300 s
  python autotrain_llama.py --scrape-only     # just update the dataset
  python autotrain_llama.py --train-only      # just train on pending samples
  python autotrain_llama.py --full            # retrain from base on the whole dataset
  python autotrain_llama.py --export-merged   # also write the merged 16-bit model
  python autotrain_llama.py --export-gguf     # also write a GGUF for llama.cpp

Everything lives in ./autotrain_data (dataset.jsonl, state.json, adapter/).
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import gc
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml
from bs4 import BeautifulSoup

LINKS_FILE = Path("saved_links.txt")
WORK_DIR = Path("autotrain_data")
DATASET_FILE = WORK_DIR / "dataset.jsonl"
STATE_FILE = WORK_DIR / "state.json"
ADAPTER_DIR = WORK_DIR / "adapter"
LOCK_FILE = WORK_DIR / ".lock"
MERGED_DIR = Path("native_ansible_model")
GGUF_DIR = Path("native_ansible_gguf")
GGUF_QUANT = "q4_k_m"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")  # only needed if API rate limit is hit
REQUEST_DELAY = 0.5
REQUIRE_HTTPS = True
CODE_EXTENSIONS = (".yml", ".yaml", ".py")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"
}

LLAMA_SERVER_URL = os.environ.get("LLAMA_SERVER_URL", "http://127.0.0.1:8080")
MAX_CHARS_PER_CHUNK = 1600
QUESTIONS_PER_CHUNK = 3
BASE_MODEL = "unsloth/Qwen2.5-Coder-7B-Instruct-bnb-4bit"
MAX_SEQ_LENGTH = 2048
LORA_R = 8
LORA_ALPHA = 16
EPOCHS = 3
LEARNING_RATE = 3e-5
MIN_NEW_SAMPLES = 1
REPLAY_RATIO = 1.0

SYSTEM_PROMPTS = {
    "code": ("You are a Senior DevOps Engineer and an expert in Ansible automation. "
             "Generate only clean, valid YAML code that is well-indented and idempotent."),
    "qa": "You answer questions using only the source excerpt provided by the user.",
}
_HTML_TAG_RE = re.compile(r"<[a-zA-Z][^>]{0,200}>")
_DOCTYPE_RE = re.compile(r"<!DOCTYPE\s", re.IGNORECASE)
_HTML_OPEN_RE = re.compile(r"<html[\s>]", re.IGNORECASE)


def is_html_content(text: str) -> bool:
    """True if the text looks like raw HTML (so it is not code)."""
    stripped = text.lstrip()
    if _DOCTYPE_RE.match(stripped) or _HTML_OPEN_RE.match(stripped):
        return True
    return len(_HTML_TAG_RE.findall(stripped[:400])) > 4


_UNICODE_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
    "\u2014": "--", "\u2015": "--",
    "\u2026": "...",
    "\u00a0": " ",
    "\u00ad": "", "\u200b": "", "\u200c": "", "\u200d": "", "\ufeff": "",
})


def clean_text(text: str) -> str:
    """Normalize smart quotes, dashes and invisible characters."""
    return text.translate(_UNICODE_MAP).strip()


def clean_content(text: str) -> str:
    """Strip control chars and blank lines/trailing whitespace; normalize unicode."""
    text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F-\x9F]", "", text)
    lines = [line.rstrip() for line in text.split("\n") if line.strip()]
    return clean_text("\n".join(lines))


_EXOTIC_RE = re.compile(r"[^\x20-\x7E\n\r\t\u00A0-\u024F]")

def strip_exotic(text: str) -> str:
    return _EXOTIC_RE.sub("", text).strip()

_ANSIBLE_DICT_KEYS = {
    "hosts", "tasks", "vars", "roles", "handlers", "become",
    "gather_facts", "name", "collections", "pre_tasks", "post_tasks",
    "vars_files", "block", "rescue", "always",
}


def is_yaml_code(text: str) -> bool:
    """Parses as YAML and looks like an Ansible artifact."""
    stripped = text.strip()
    if not stripped:
        return False
    try:
        loaded = yaml.safe_load(stripped)
    except yaml.YAMLError:
        return False
    if isinstance(loaded, dict):
        return bool(set(loaded.keys()) & _ANSIBLE_DICT_KEYS)
    if isinstance(loaded, list):
        for item in loaded:
            if not isinstance(item, dict):
                continue
            keys = set(item.keys())
            if keys & _ANSIBLE_DICT_KEYS:
                return True
            if any(isinstance(k, str) and (k.islower() or "." in k) for k in keys):
                return True
    return False


_PYTHON_ANSIBLE_MARKERS = (
    "AnsibleModule", "ansible.module_utils", "ansible_collections",
    "from ansible", "import ansible", "DOCUMENTATION =", "DOCUMENTATION=",
    "EXAMPLES =", "EXAMPLES=", "RETURN =", "RETURN=",
    "ActionModule", "CallbackBase", "LookupBase", "FilterModule",
)


def is_python_code(text: str, require_ansible_context: bool = True) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    try:
        ast.parse(stripped)
    except (SyntaxError, ValueError):
        return False
    if not require_ansible_context:
        return True
    return any(marker in stripped for marker in _PYTHON_ANSIBLE_MARKERS)

_GITHUB_URL_RE = re.compile(
    r"github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?"
    r"(?:/(?:tree|blob)/(?P<branch>[^/]+)(?:/(?P<path>[^?#]*))?)?"
    r"/?(?:[?#].*)?$"
)


def _github_api_headers() -> dict:
    h = dict(HEADERS)
    h["Accept"] = "application/vnd.github+json"
    if GITHUB_TOKEN:
        h["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return h


def parse_github_url(url: str):
    m = _GITHUB_URL_RE.search(url.strip())
    if not m or not m.group("owner") or not m.group("repo"):
        return None
    return m.group("owner"), m.group("repo"), m.group("branch"), m.group("path")


def list_repo_code_urls(owner, repo, branch=None, subpath=None) -> list[str]:
    """Raw URLs of every .yml/.yaml/.py file in the repo (optionally under subpath)."""
    if not branch:
        r = requests.get(f"https://api.github.com/repos/{owner}/{repo}",
                         headers=_github_api_headers(), timeout=20)
        r.raise_for_status()
        branch = r.json()["default_branch"]

    r = requests.get(
        f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1",
        headers=_github_api_headers(), timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("truncated"):
        print("   [warn] GitHub truncated the tree (huge repo); some files may be missing")

    raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/"
    subpath = subpath.strip("/") if subpath else None
    urls = []
    for item in data.get("tree", []):
        if item.get("type") != "blob":
            continue
        path = item["path"]
        if subpath and not (path == subpath or path.startswith(subpath + "/")):
            continue
        if path.endswith(CODE_EXTENSIONS):
            urls.append(raw_base + path)
    return urls


def expand_seed(seed: str) -> list[str]:
    """One line of the links file -> the concrete URLs to fetch."""
    if "github.com" not in seed:
        return [seed]
    parsed = parse_github_url(seed)
    if not parsed:
        return [seed]
    owner, repo, branch, path = parsed
    if "/blob/" in seed:
        if path and path.endswith(CODE_EXTENSIONS):
            return [seed.replace("/blob/", "/raw/")]
        print(f"   [skip] not a YAML/Python file: {seed}")
        return []
    print(f"   Traversing {owner}/{repo}{' (' + path + ')' if path else ''} ...")
    try:
        urls = list_repo_code_urls(owner, repo, branch, path)
    except Exception as e:
        print(f"   [error] could not list repo: {e}")
        return []
    print(f"   Found {len(urls)} file(s)")
    return urls

def http_get(url: str) -> requests.Response:
    if REQUIRE_HTTPS and urlparse(url).scheme != "https":
        raise ValueError("only HTTPS URLs are allowed (set REQUIRE_HTTPS=False to relax)")
    resp = requests.get(url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    if REQUIRE_HTTPS and urlparse(resp.url).scheme != "https":
        raise ValueError(f"redirected to non-HTTPS URL: {resp.url}")
    return resp


def label_for(url: str) -> str:
    """Human-readable prompt label for a file URL (owner/repo: path/to/file.yml)."""
    p = urlparse(url)
    parts = [x for x in p.path.split("/") if x]
    if p.netloc == "raw.githubusercontent.com" and len(parts) >= 4:
        return f"{parts[0]}/{parts[1]}: {'/'.join(parts[3:])}"
    if p.netloc == "github.com" and len(parts) >= 5 and parts[2] in ("raw", "blob"):
        return f"{parts[0]}/{parts[1]}: {'/'.join(parts[4:])}"
    return parts[-1] if parts else url


_QA_DISABLED = False


def split_into_chunks(text: str, size: int = MAX_CHARS_PER_CHUNK) -> list[str]:
    chunks = []
    while text:
        if len(text) <= size:
            chunks.append(text)
            break
        cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    return [c for c in chunks if c]


def make_qa_samples(url: str, chunk: str) -> list[tuple[str, str, str]]:
    """Ask the llama.cpp teacher for Q&A pairs; keep only verbatim answers."""
    global _QA_DISABLED
    if _QA_DISABLED:
        return []

    prompt = f"""
Create up to {QUESTIONS_PER_CHUNK} useful question-and-answer pairs
from the excerpt below.

Rules:
- Answers must be copied exactly from the excerpt.
- Do not use outside knowledge.
- Skip a question if the excerpt does not directly answer it.
- Return JSON only, in this format:
{{"qa":[{{"question":"...","answer":"..."}}]}}

Excerpt:
{chunk}
""".strip()
    try:
        resp = requests.post(
            f"{LLAMA_SERVER_URL}/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
            },
            timeout=300,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"   [warn] llama-server at {LLAMA_SERVER_URL} unavailable ({e}) "
              f"- Q&A generation disabled this run")
        _QA_DISABLED = True
        return []
    try:
        content = resp.json()["choices"][0]["message"]["content"]
        pairs = json.loads(content).get("qa", [])
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return []

    out = []
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        q = str(pair.get("question", "")).strip()
        a = str(pair.get("answer", "")).strip()
        if not q or not a or a not in chunk:
            continue
        human = ("Answer using only the source excerpt. "
                 "If it doesn't contain the answer, say so.\n"
                 f"Source URL: {url}\nExcerpt: {chunk}\nQuestion: {q}\nAnswer:")
        out.append(("qa", human, a))
    return out


def extract_samples(url: str, resp: requests.Response, use_qa: bool) -> list[tuple[str, str, str]]:
    """Return [(kind, human_prompt, assistant_answer), ...] for one fetched URL."""
    path = urlparse(url).path.lower()
    is_direct_file = path.endswith(CODE_EXTENSIONS)
    raw_text = resp.text.strip()

    if is_direct_file:
        name = label_for(url)
        if is_html_content(raw_text):
            print(f"   [skip] looks like HTML: {name}")
            return []
        if path.endswith(".py"):
            if not is_python_code(raw_text, require_ansible_context=False):
                print(f"   [skip] not valid Python: {name}")
                return []
            print(f"   [ok] Python: {name}")
            return [("code", f"Ansible Python module/script for: {name}", raw_text)]
        if not is_yaml_code(raw_text):
            print(f"   [skip] no Ansible YAML detected: {name}")
            return []
        print(f"   [ok] YAML: {name}")
        return [("code", f"Ansible Playbook for: {name}", raw_text)]

    soup = BeautifulSoup(resp.text, "html.parser")
    title_tag = soup.find("title")
    title = title_tag.get_text(strip=True) if title_tag else "Ansible Guide"
    title = clean_text(re.sub(r"\s+", " ", title)[:160])

    yaml_blocks, python_blocks = [], []

    def classify(block: str):
        if len(block) <= 100 or is_html_content(block):
            return
        if is_yaml_code(block):
            yaml_blocks.append(block)
        elif is_python_code(block, require_ansible_context=True):
            python_blocks.append(block)

    for pre in soup.find_all("pre"):
        classify((pre.find("code") or pre).get_text().strip())
    for selector in ("div.highlight", "pre.highlight", "div.code",
                     "div.language-yaml", "div.language-python", "div.language-py"):
        for el in soup.select(selector):
            classify(el.get_text().strip())

    samples: list[tuple[str, str, str]] = []
    if yaml_blocks:
        samples.append(("code", f"Ansible Playbook for: {title}", max(yaml_blocks, key=len)))
    elif python_blocks:
        samples.append(("code", f"Ansible Python module/script for: {title}",
                        max(python_blocks, key=len)))

    if use_qa and not _QA_DISABLED:
        for tag in soup(["script", "style", "nav", "footer", "header", "pre"]):
            tag.decompose()
        text = " ".join(soup.get_text(" ").split())
        if len(text) > 200:
            for chunk in split_into_chunks(text):
                samples.extend(make_qa_samples(url, chunk))

    print(f"   [{'ok' if samples else 'skip'}] {len(samples)} sample(s): {title}")
    return samples

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def _atomic_write(path: Path, writer) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        writer(f)
    os.replace(tmp, path)


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"sources": {}, "trainings": []}


def save_state(state: dict) -> None:
    _atomic_write(STATE_FILE, lambda f: json.dump(state, f, indent=2, ensure_ascii=False))


def load_rows() -> list[dict]:
    if not DATASET_FILE.exists():
        return []
    with open(DATASET_FILE, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def save_rows(rows: list[dict]) -> None:
    def w(f):
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    _atomic_write(DATASET_FILE, w)


def make_row(source: str, kind: str, human: str, gpt: str) -> dict | None:
    human = strip_exotic(clean_text(human))
    gpt = strip_exotic(clean_content(gpt) if kind == "code" else clean_text(gpt))
    if len(gpt) < 10:
        return None
    return {
        "id": _sha(f"{source}\0{kind}\0{human}\0{gpt}")[:20],
        "chash": _sha(gpt)[:20],
        "source": source,
        "kind": kind,
        "trained": False,
        "conversations": [{"from": "human", "value": human},
                          {"from": "gpt", "value": gpt}],
    }


def apply_samples(rows: list[dict], url: str, samples) -> list[dict]:
    """Replace everything previously stored for `url` with fresh samples."""
    old_trained = {r["id"] for r in rows if r["source"] == url and r["trained"]}
    others = [r for r in rows if r["source"] != url]
    seen_code = {r["chash"] for r in others if r["kind"] == "code"}

    fresh = []
    for kind, human, gpt in samples:
        row = make_row(url, kind, human, gpt)
        if row is None:
            continue
        if kind == "code" and row["chash"] in seen_code:
            continue
        row["trained"] = row["id"] in old_trained
        fresh.append(row)
        if kind == "code":
            seen_code.add(row["chash"])
    return others + fresh

def read_links(path: Path) -> list[str] | None:
    if not path.exists():
        path.write_text(
            "# One URL per line. Lines starting with # are ignored.\n"
            "# GitHub repo / /tree/branch/subdir / /blob/file links are expanded to\n"
            "# every .yml/.yaml/.py file found, including subdirectories.\n"
            "# Just append new links here - the next run picks them up.\n",
            encoding="utf-8")
        print(f"Created {path} - add your URLs and run again.")
        return None
    with open(path, encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]


def scrape_step(links_file: Path, use_qa: bool) -> None:
    seeds = read_links(links_file)
    if seeds is None:
        return
    print(f"Loaded {len(seeds)} seed URL(s)")
    state, rows = load_state(), load_rows()
    changed = unchanged = failed = 0

    def flush():
        save_rows(rows)
        save_state(state)

    try:
        for i, seed in enumerate(seeds, 1):
            print(f"[{i}/{len(seeds)}] {seed}")
            for url in expand_seed(seed):
                try:
                    resp = http_get(url)
                except Exception as e:
                    print(f"   [error] {url}: {e}")
                    failed += 1
                    continue
                digest = hashlib.sha256(resp.content).hexdigest()
                prev = state["sources"].get(url)
                if prev and prev["sha256"] == digest:
                    unchanged += 1
                    continue
                print(f"   {'Updated' if prev else 'New'}: {url}")
                try:
                    samples = extract_samples(url, resp, use_qa)
                except Exception as e:
                    print(f"   [error] processing {url}: {e}")
                    failed += 1
                    continue
                rows = apply_samples(rows, url, samples)
                state["sources"][url] = {
                    "sha256": digest,
                    "samples": len(samples),
                    "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
                changed += 1
                if changed % 25 == 0:
                    flush()
                time.sleep(REQUEST_DELAY)
    finally:
        flush()
    pending = sum(1 for r in rows if not r["trained"])
    print(f"Scrape done: {changed} new/updated, {unchanged} unchanged, {failed} failed. "
          f"Dataset: {len(rows)} samples, {pending} pending training.")

def pending_count() -> int:
    return sum(1 for r in load_rows() if not r["trained"])


def train_step(full: bool, export_merged: bool, export_gguf: bool = False) -> None:
    rows = load_rows()
    new = [r for r in rows if not r["trained"]]
    resume = (not full) and ADAPTER_DIR.exists()

    if full or not resume:
        train_rows = rows
    else:
        if len(new) < MIN_NEW_SAMPLES:
            print("Nothing new to train on.")
            return
        old = [r for r in rows if r["trained"]]
        k = min(len(old), int(len(new) * REPLAY_RATIO))
        train_rows = new + random.Random(42).sample(old, k)
    if not train_rows:
        print("Dataset is empty - nothing to train.")
        return
    print(f"Training mode: {'resume adapter' if resume else 'from base model'} | "
          f"{len(new)} new of {len(train_rows)} samples in this run")

    import unsloth
    from unsloth import FastLanguageModel
    try:
        from unsloth import get_chat_template
    except ImportError:
        from unsloth.chat_templates import get_chat_template
    import torch
    import datasets
    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer

    if sys.version_info >= (3, 14):
        class FakeHasher:
            def __init__(self, *a, **k): pass
            def update(self, *a, **k): pass
            def hash(self, *a, **k): return "python314_fixed_hash"
            def hexdigest(self, *a, **k): return "53a45da08ea554c162af631c80e64ebe"
        datasets.fingerprint.Hasher = FakeHasher
        datasets.fingerprint.generate_fingerprint = lambda *a, **k: "53a45da08ea554c162af631c80e64ebe"

    os.environ.setdefault("PYTORCH_ALLOC_CONF", "expandable_segments:True,max_split_size_mb:128")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=str(ADAPTER_DIR) if resume else BASE_MODEL,
        max_seq_length=MAX_SEQ_LENGTH,
        dtype=None,
        load_in_4bit=True,
    )
    if resume:
        FastLanguageModel.for_training(model)
    else:
        model = FastLanguageModel.get_peft_model(
            model,
            r=LORA_R,
            target_modules=["q_proj", "v_proj", "k_proj", "o_proj"],
            lora_alpha=LORA_ALPHA,
            lora_dropout=0.0,
            bias="none",
            use_gradient_checkpointing="unsloth",
            random_state=3407,
        )
    tokenizer = get_chat_template(tokenizer, chat_template="qwen-2.5")

    texts, too_long = [], 0
    for r in train_rows:
        convo = r["conversations"]
        messages = [
            {"role": "system", "content": SYSTEM_PROMPTS[r["kind"]]},
            {"role": "user", "content": convo[0]["value"]},
            {"role": "assistant", "content": convo[1]["value"]},
        ]
        text = tokenizer.apply_chat_template(messages, tokenize=False,
                                             add_generation_prompt=False)
        if len(tokenizer(text, add_special_tokens=False)["input_ids"]) > MAX_SEQ_LENGTH:
            too_long += 1
            continue
        texts.append(text)
    print(f"{len(texts)} samples usable, {too_long} skipped (longer than {MAX_SEQ_LENGTH} tokens)")
    if not texts:
        raise RuntimeError("No usable training samples (all exceed MAX_SEQ_LENGTH?)")
    random.Random(42).shuffle(texts)
    dataset = Dataset.from_dict({"text": texts})

    bf16 = torch.cuda.is_available() and torch.cuda.is_bf16_supported()
    cfg_kwargs = dict(
        per_device_train_batch_size=1,
        gradient_accumulation_steps=8,
        optim="adamw_torch",
        learning_rate=LEARNING_RATE,
        num_train_epochs=EPOCHS,
        warmup_ratio=0.05,
        fp16=not bf16,
        bf16=bf16,
        logging_steps=5,
        output_dir=str(WORK_DIR / "checkpoints"),
        report_to="none",
        weight_decay=0.05,
        lr_scheduler_type="cosine",
        save_strategy="no",
        seed=3407,
        packing=False,
        dataset_text_field="text",
    )
    cfg_fields = {f.name for f in dataclasses.fields(SFTConfig)}
    cfg_kwargs["max_seq_length" if "max_seq_length" in cfg_fields else "max_length"] = MAX_SEQ_LENGTH
    args = SFTConfig(**cfg_kwargs)
    try:
        trainer = SFTTrainer(model=model, processing_class=tokenizer,
                             train_dataset=dataset, args=args)
    except TypeError:
        trainer = SFTTrainer(model=model, tokenizer=tokenizer,
                             train_dataset=dataset, args=args)

    try:
        from unsloth.chat_templates import train_on_responses_only
        trainer = train_on_responses_only(
            trainer,
            instruction_part="<|im_start|>user\n",
            response_part="<|im_start|>assistant\n",
        )
    except Exception as e:
        print(f"[warn] train_on_responses_only unavailable ({e}); training on full text")

    print("Starting training ...")
    trainer.train()
    tmp_dir = WORK_DIR / "adapter.new"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    model.save_pretrained(str(tmp_dir))
    tokenizer.save_pretrained(str(tmp_dir))
    prev_dir = WORK_DIR / "adapter.prev"

    if ADAPTER_DIR.exists():
        shutil.rmtree(prev_dir, ignore_errors=True)
        ADAPTER_DIR.rename(prev_dir)
    tmp_dir.rename(ADAPTER_DIR)
    print(f"Adapter saved to {ADAPTER_DIR.resolve()}")

    if export_merged:
        print("Merging LoRA into 16-bit model ...")
        model.save_pretrained_merged(str(MERGED_DIR), tokenizer, save_method="merged_16bit")
        print(f"Merged model saved to {MERGED_DIR.resolve()}")

    if export_gguf:
        print(f"Exporting GGUF ({GGUF_QUANT}) for llama.cpp ...")
        model.save_pretrained_gguf(str(GGUF_DIR), tokenizer, quantization_method=GGUF_QUANT)
        print(f"GGUF saved to {GGUF_DIR.resolve()}")

    used = {r["id"] for r in train_rows}
    rows = load_rows()
    for r in rows:
        if r["id"] in used:
            r["trained"] = True
    save_rows(rows)
    state = load_state()
    state["trainings"].append({
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "full" if not resume else "incremental",
        "samples": len(texts),
        "skipped_too_long": too_long,
    })
    save_state(state)

    del trainer, model
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    print("Training complete.")

def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextmanager
def single_instance():
    """Prevent two runs (e.g. cron overlap) from touching the dataset at once."""
    if os.environ.get("AUTOTRAIN_CHILD"):
        yield
        return
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                pid = int(LOCK_FILE.read_text().strip() or 0)
            except (ValueError, OSError):
                pid = 0
            stale = (not _pid_alive(pid)) if pid else True
            if os.name == "nt":
                stale = time.time() - LOCK_FILE.stat().st_mtime > 48 * 3600
            if not stale:
                raise SystemExit(f"Another autotrain run is active (pid {pid}); exiting.")
            LOCK_FILE.unlink(missing_ok=True)
    else:
        raise SystemExit("Could not acquire lock.")
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    try:
        yield
    finally:
        LOCK_FILE.unlink(missing_ok=True)


def maybe_train(args) -> None:
    pending = pending_count()
    if not args.full and pending < MIN_NEW_SAMPLES:
        print(f"No training needed ({pending} pending samples).")
        return
    cmd = [sys.executable, str(Path(__file__).resolve()), "--train-only"]
    if args.full:
        cmd.append("--full")
    if args.export_merged:
        cmd.append("--export-merged")
    if args.export_gguf:
        cmd.append("--export-gguf")
    env = dict(os.environ, AUTOTRAIN_CHILD="1")
    rc = subprocess.run(cmd, env=env).returncode
    if rc != 0:
        print(f"[error] training process exited with code {rc}; "
              f"samples stay pending and will be retried.")


def run_once(args) -> None:
    with single_instance():
        if not args.train_only:
            scrape_step(args.links, use_qa=not args.no_qa)
        if args.train_only:
            train_step(args.full, args.export_merged, args.export_gguf)
        elif not args.scrape_only:
            maybe_train(args)


def watch(args) -> None:
    print(f"Watching {args.links} every {args.watch}s "
          f"(full re-check of all pages every {args.recheck_hours}h). Ctrl+C to stop.")
    last_mtime, last_scrape = None, 0.0
    while True:
        try:
            mtime = args.links.stat().st_mtime if args.links.exists() else None
            due = (mtime != last_mtime
                   or time.time() - last_scrape > args.recheck_hours * 3600)
            with single_instance():
                if due:
                    last_mtime, last_scrape = mtime, time.time()
                    scrape_step(args.links, use_qa=not args.no_qa)
                maybe_train(args)
        except SystemExit as e:
            print(e)
        except Exception:
            traceback.print_exc()
        time.sleep(args.watch)


def main() -> None:
    global MIN_NEW_SAMPLES
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--links", type=Path, default=LINKS_FILE, help="file with one URL per line")
    ap.add_argument("--watch", type=int, default=0, metavar="SECONDS",
                    help="keep running, polling the links file every N seconds")
    ap.add_argument("--recheck-hours", type=float, default=24,
                    help="in --watch mode, re-fetch all pages to detect edits this often")
    ap.add_argument("--scrape-only", action="store_true")
    ap.add_argument("--train-only", action="store_true")
    ap.add_argument("--full", action="store_true", help="retrain from the base model on all data")
    ap.add_argument("--export-merged", action="store_true", help="also save merged 16-bit model")
    ap.add_argument("--export-gguf", action="store_true", help="also export a GGUF for llama.cpp")
    ap.add_argument("--no-qa", action="store_true", help="skip llama.cpp Q&A generation from prose")
    ap.add_argument("--min-new", type=int, default=MIN_NEW_SAMPLES,
                    help="minimum new samples before a training run starts")
    args = ap.parse_args()
    MIN_NEW_SAMPLES = args.min_new

    if args.watch > 0:
        watch(args)
    else:
        run_once(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
