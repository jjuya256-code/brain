"""Local multilingual E5 embeddings with a fixed, verified ONNX bundle."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import threading
import time

MANIFEST = Path(__file__).with_name('embedding-model.json')
IDLE_RELEASE_SECONDS = 600


def chunk_page(text, *, size=500):
    text = text.strip()
    if not text or size < 2:
        return []
    first, separator, rest = text.partition('\n')
    prefix = first[:size // 2] + '\n' if separator and first.startswith('Sheet: ') else ''
    body = rest.strip() if prefix else text
    width = size - len(prefix)
    chunks, current = [], ''
    for sentence in re.split(r'(?<=[.。!?])\s+|\n+', body):
        sentence = sentence.strip()
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) > width:
            chunks.append(prefix + current)
            current = ''
        while len(sentence) > width:
            split = sentence.rfind(' ', width // 2, width + 1)
            split = split if split != -1 else width
            chunks.append(prefix + sentence[:split].rstrip())
            sentence = sentence[split:].lstrip()
        if sentence:
            current = f'{current}\n{sentence}' if current else sentence
    if current:
        chunks.append(prefix + current)
    return chunks


class OnnxEmbedder:
    def __init__(self, manifest, directory):
        from tokenizers import Tokenizer
        import numpy as np
        import onnxruntime as ort

        self.np = np
        self.model_id = manifest['model_id']
        self.dims = manifest['dims']
        self.query_prefix = manifest.get('query_prefix', 'query: ')
        self.passage_prefix = manifest.get('passage_prefix', 'passage: ')
        self.tokenizer = Tokenizer.from_file(str(directory / 'tokenizer.json'))
        pad = self.tokenizer.token_to_id('<pad>')
        self.tokenizer.enable_padding(pad_id=pad if pad is not None else 1, pad_token='<pad>')
        self.tokenizer.enable_truncation(max_length=manifest.get('max_tokens', 512))
        self._ort = ort
        ort.disable_telemetry_events()
        self._path = directory / 'model.onnx'
        self._model_hash = next(row['sha256'] for row in manifest['files'] if row['name'] == 'model.onnx')
        self.guard = threading.Lock()
        self._release_timer = None
        self._last_use = time.monotonic()
        self._open_session()
        self._schedule_release(IDLE_RELEASE_SECONDS)

    def _open_session(self):
        options = self._ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = self._ort.InferenceSession(str(self._path), options, providers=['CPUExecutionProvider'])
        self.inputs = {item.name for item in self.session.get_inputs()}
        self.output = self.session.get_outputs()[0].name

    def _schedule_release(self, delay):
        self._release_timer = threading.Timer(delay, self._release_if_idle)
        self._release_timer.daemon = True
        self._release_timer.start()

    def _release_if_idle(self):
        with self.guard:
            self._release_timer = None
            remaining = self._last_use + IDLE_RELEASE_SECONDS - time.monotonic()
            if remaining > 0:
                self._schedule_release(remaining)
            else:
                self.session = None

    def _embed(self, texts, prefix):
        with self.guard:
            if self.session is None:
                with self._path.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != self._model_hash:
                        raise ValueError('The embedding model changed.')
                self._open_session()
            self._last_use = time.monotonic()
            if self._release_timer is None:
                self._schedule_release(IDLE_RELEASE_SECONDS)
            tokens = self.tokenizer.encode_batch([prefix + text for text in texts])
            mask = self.np.array([token.attention_mask for token in tokens], dtype=self.np.int64)
            data = {'input_ids': self.np.array([token.ids for token in tokens], dtype=self.np.int64),
                    'attention_mask': mask, 'token_type_ids': self.np.zeros_like(mask)}
            output, = self.session.run([self.output], {key: data[key] for key in self.inputs})
            if output.ndim == 3:
                output = (output * mask[..., None]).sum(axis=1) / mask.sum(axis=1)[:, None].clip(min=1)
            if output.shape != (len(texts), self.dims):
                raise ValueError('Unexpected embedding output shape.')
            return (output / self.np.linalg.norm(output, axis=1, keepdims=True).clip(min=1e-12)).tolist()

    def embed_query(self, text):
        return self._embed([text], self.query_prefix)[0]

    def embed_passages(self, texts):
        return self._embed(texts, self.passage_prefix)



def load_embedder(directory):
    """Load only the explicitly supplied, checksum-verified model files."""
    directory = Path(directory)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        path = directory / entry["name"]
        if path.stat().st_size != entry["size"]:
            raise ValueError(f"Incorrect model file size: {path.name}")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]:
                raise ValueError(f"Incorrect model checksum: {path.name}")
    return OnnxEmbedder(manifest, directory)
