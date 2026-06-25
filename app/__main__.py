from pathlib import Path

import yaml


def main() -> None:
    config_path = Path("config.yaml")
    config = {}

    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as file:
            config = yaml.safe_load(file) or {}

    app_name = config.get("app", {}).get("name", "fb-monitor")
    print(f"{app_name} started")


if __name__ == "__main__":
    main()
