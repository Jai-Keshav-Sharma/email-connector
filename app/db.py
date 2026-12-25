from pymongo.asynchronous.mongo_client import AsyncMongoClient

from app.settings import settings

client = AsyncMongoClient(
    settings.mongodb_uri,
    serverSelectionTimeoutMS=5000,
    appname="email-connector",
    tz_aware=True,
)
database = client[settings.mongodb_db]

accounts = database[settings.mongodb_accounts_collection]
jobs = database[settings.mongodb_jobs_collection]
messages = database[settings.mongodb_messages_collection]
states = database[settings.mongodb_states_collection]
sends = database[settings.mongodb_sends_collection]
tenant_settings = database[settings.mongodb_tenant_settings_collection]


async def ensure_indexes() -> None:
    await accounts.create_index("account_id", unique=True)
    await accounts.create_index(
        [("provider", 1), ("email", 1)],
        unique=True,
        partialFilterExpression={"email": {"$type": "string"}},
    )
    await accounts.create_index("watch.subscription_id")
    await accounts.create_index("watch.expires_at")
    await accounts.create_index("status")

    await jobs.create_index([("status", 1), ("run_at", 1)])
    await jobs.create_index(
        [("job_type", 1), ("account_id", 1), ("payload.message_id", 1)],
        unique=True,
        partialFilterExpression={"active": True},
    )
    await jobs.create_index("account_id")

    await messages.create_index(
        [("account_id", 1), ("message_id", 1)], unique=True
    )
    await messages.create_index([("account_id", 1), ("created_at", -1)])
    await messages.create_index([("account_id", 1), ("thread_id", 1)])

    await states.create_index("created_at", expireAfterSeconds=600)

    await sends.create_index(
        [("account_id", 1), ("idempotency_key", 1)], unique=True
    )

    await tenant_settings.create_index("namespace", unique=True)


async def close() -> None:
    await client.close()
