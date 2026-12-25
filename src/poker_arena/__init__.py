def main() -> None:
    """Run the arena server, reading configuration from the environment and .env."""
    import uvicorn
    from dotenv import load_dotenv

    load_dotenv(".env")  # real environment variables win

    from .app import create_app
    from .config import Settings

    settings = Settings.from_env()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, ws_max_size=64 * 1024)
