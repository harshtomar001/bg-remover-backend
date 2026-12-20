from sqlalchemy import text
from app.db.database import engine


def main() -> None:
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT version()"))
            print("PostgreSQL connection successful!")
            print(result.scalar())

    except Exception as error:
        print("Database connection failed!")
        print(error)

    finally:
        engine.dispose()


if __name__ == "__main__":
    main()