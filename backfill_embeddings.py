"""Embed every judged attack in `results` that is not yet in attack_embeddings.
Safe to run repeatedly: already-indexed rows are skipped."""
from dotenv import load_dotenv
load_dotenv()

from app.core.vector_store import backfill

new, total = backfill()
print("Embedding backfill complete.")
print(f"  newly indexed: {new}")
print(f"  total indexed: {total}")
