import argparse
from datetime import date
from pathlib import Path

from app.services.experiments import run_experiments


def main():
    parser = argparse.ArgumentParser(description="Система планирования утилизации")
    commands = parser.add_subparsers(dest="command", required=True)
    experiment = commands.add_parser("experiment", help="Запустить воспроизводимый учебный эксперимент")
    experiment.add_argument("--seed", type=int, default=42)
    experiment.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 1, 1))
    experiment.add_argument("--count", type=int, default=500)
    experiment.add_argument("--output", type=Path, default=Path("var/experiment"))
    args = parser.parse_args()
    if args.command == "experiment":
        report = run_experiments(args.output, args.seed, args.as_of, args.count)
        print(f"Расчёт завершён. SHA-256 набора: {report['dataset_sha256']}. Файлы: {args.output}")


if __name__ == "__main__":
    main()
