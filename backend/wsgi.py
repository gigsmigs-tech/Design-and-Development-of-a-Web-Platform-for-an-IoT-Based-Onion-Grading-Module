from pathlib import Path
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env", override=True)

from app import create_app

app = create_app("config.DevConfig")

if __name__ == "__main__":
    app.run()
