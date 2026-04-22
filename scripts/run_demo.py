"""
End-to-end demo.

Runs the full pipeline:
  1. Start with a fresh database
  2. Simulate a couple of hours of datacenter telemetry
  3. Detect anomalies (rules + trained classifier)
  4. For each anomaly, run the LLM agent (real Claude if ANTHROPIC_API_KEY
     is set, otherwise rule-based fallback)
  5. Execute suggested mitigations (mocked) through the approval gate

Run:
    python -m scripts.run_demo
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
from pathlib import Path

from src.orchestrator import Orchestrator
from src.actuators import auto_approve_readonly


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=int, default=120)
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--fresh", action="store_true",
                        help="Wipe the database before running")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if args.fresh and Path("data/netops.db").exists():
        Path("data/netops.db").unlink()
        print("[fresh] removed existing database")

    orch = Orchestrator(
        window_seconds=60,
        approver=auto_approve_readonly,   # auto-approve only read-only "investigate"
    )

    llm_mode = "Claude (real)" if orch.agent.has_real_llm() else "rule-based fallback"
    ml_mode = "loaded" if orch.ml.is_ready() else "NOT loaded — run scripts/train_classifier.py"
    rag_mode = f"{len(orch.incidents.items)} past incidents" if orch.incidents.items else "empty — run scripts/seed_incidents.py"

    print(f"\n{'=' * 72}")
    print(f" NetOps-AI end-to-end demo")
    print(f"{'=' * 72}")
    print(f"  LLM agent    : {llm_mode}")
    print(f"  ML detector  : {ml_mode}")
    print(f"  RAG store    : {rag_mode}")
    print(f"  Duration     : {args.minutes} min @ {args.interval}s interval")
    print(f"{'=' * 72}\n")

    summary = orch.run_historical(
        minutes=args.minutes, interval_s=args.interval, seed=args.seed,
    )

    print(f"\n{'=' * 72}")
    print(f" SUMMARY")
    print(f"{'=' * 72}")
    print(f"  Samples ingested     : {summary['samples_ingested']:,}")
    print(f"  Scenarios injected   : {summary['scenarios_injected']}")
    print(f"  Incidents processed  : {summary['incidents_processed']}")


if __name__ == "__main__":
    main()
