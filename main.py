"""Download Accelerator CLI: точка входа и разбор аргументов."""

import typer

app = typer.Typer(add_completion=False, help="Ускоренная загрузка файлов по HTTP/HTTPS.")


@app.command()
def main() -> None:
    """Заглушка: реализация появится в Task 7."""
    raise typer.Exit(0)


if __name__ == "__main__":
    app()
