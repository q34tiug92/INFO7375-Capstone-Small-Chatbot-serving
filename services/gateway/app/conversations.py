"""Owner-scoped DynamoDB conversation history. Only complete turns are visible."""
import asyncio
import time
from datetime import datetime, timezone

from botocore.exceptions import BotoCoreError, ClientError


class ConversationNotFound(Exception):
    pass


class ConversationConflict(Exception):
    pass


class StoreUnavailable(Exception):
    pass


def _partition(owner: str, conversation_id: str) -> str:
    # Never accept a partition key supplied by the HTTP client.
    if not owner or not conversation_id or "#" in conversation_id:
        raise ValueError("Invalid conversation key")
    return f"USER#{owner}#CONV#{conversation_id}"


def _key(partition: str, turn: int | None = None) -> dict:
    return {
        "PK": {"S": partition},
        "SK": {"S": "META" if turn is None else f"TURN#{turn:012d}"},
    }


async def _run(operation, *args, **kwargs):
    """Keep synchronous SDK calls and retries off the event loop."""
    try:
        return await asyncio.to_thread(operation, *args, **kwargs)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        reasons = {item.get("Code") for item in exc.response.get("CancellationReasons", [])}
        if code == "TransactionConflictException" or reasons.intersection(
            {"ConditionalCheckFailed", "TransactionConflict"}
        ):
            raise ConversationConflict from exc
        raise StoreUnavailable from exc
    except BotoCoreError as exc:
        raise StoreUnavailable from exc


class ConversationStore:
    def __init__(self, client, table_name: str):
        self.client = client
        self.table_name = table_name

    async def ensure_table(self) -> None:
        """Bootstrap the local emulator only."""
        await _run(self._ensure_table)

    def _ensure_table(self):
        try:
            self.client.create_table(
                TableName=self.table_name,
                AttributeDefinitions=[
                    {"AttributeName": "PK", "AttributeType": "S"},
                    {"AttributeName": "SK", "AttributeType": "S"},
                ],
                KeySchema=[
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "SK", "KeyType": "RANGE"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
        except self.client.exceptions.ResourceInUseException:
            pass
        self.client.get_waiter("table_exists").wait(
            TableName=self.table_name, WaiterConfig={"Delay": 1, "MaxAttempts": 10}
        )

    async def load(self, owner: str, conversation_id: str) -> tuple[int, list[dict[str, str]]]:
        return await _run(self._load, _partition(owner, conversation_id))

    def _load(self, partition):
        pages = self.client.get_paginator("query").paginate(
            TableName=self.table_name,
            ConsistentRead=True,
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": {"S": partition}},
        )
        # Sort order puts META first and each TURN in chronological order.
        rows = (row for page in pages for row in page["Items"])
        meta = next(rows, None)
        if not meta or meta["SK"]["S"] != "META" or "deleted" in meta:
            raise ConversationNotFound
        version = int(meta["version"]["N"])
        messages = []
        for number, row in enumerate(rows, 1):
            if number > version:
                break  # A later page may already include a concurrent append.
            if row["SK"] != _key(partition, number)["SK"]:
                raise ConversationConflict
            for role in ("user", "assistant"):
                messages.append({"role": role, "content": row[role]["S"]})
        if len(messages) != version * 2:
            raise ConversationConflict  # Never return a partially deleted history.
        return version, messages

    async def commit_turn(
        self,
        owner: str,
        conversation_id: str,
        version: int,
        user_text: str,
        assistant_text: str,
        request_id: str,
    ) -> None:
        partition = _partition(owner, conversation_id)
        number = version + 1
        meta = {
            "TableName": self.table_name,
            "Item": {**_key(partition), "version": {"N": str(number)}},
            "ConditionExpression": "attribute_not_exists(PK)",
        }
        if version:
            meta.update(
                ConditionExpression="#v = :expected AND attribute_not_exists(#deleted)",
                ExpressionAttributeNames={"#v": "version", "#deleted": "deleted"},
                ExpressionAttributeValues={":expected": {"N": str(version)}},
            )
        turn = {
            "TableName": self.table_name,
            "Item": {
                **_key(partition, number),
                "user": {"S": user_text},
                "assistant": {"S": assistant_text},
                "request_id": {"S": request_id},
                "created_at": {"S": datetime.now(timezone.utc).isoformat()},
            },
            "ConditionExpression": "attribute_not_exists(PK)",
        }
        await _run(
            self.client.transact_write_items,
            TransactItems=[{"Put": meta}, {"Put": turn}],
        )

    async def delete(self, owner: str, conversation_id: str) -> None:
        await _run(self._delete, _partition(owner, conversation_id))

    def _delete(self, partition):
        # Hide the conversation and stop in-flight appends before removing any
        # turn. A failed cleanup leaves this marker in place for a DELETE retry.
        meta_key = _key(partition)
        try:
            result = self.client.update_item(
                TableName=self.table_name,
                Key=meta_key,
                ConditionExpression="attribute_exists(PK)",
                UpdateExpression="SET #deleted = :yes",
                ExpressionAttributeNames={"#deleted": "deleted"},
                ExpressionAttributeValues={":yes": {"BOOL": True}},
                ReturnValues="ALL_NEW",
            )
        except self.client.exceptions.ConditionalCheckFailedException as exc:
            raise ConversationNotFound from exc
        version = int(result["Attributes"]["version"]["N"])
        for start in range(1, version + 1, 25):
            batch = [
                {"DeleteRequest": {"Key": _key(partition, turn)}}
                for turn in range(start, min(start + 25, version + 1))
            ]
            pending = {self.table_name: batch}
            for attempt in range(5):
                result = self.client.batch_write_item(RequestItems=pending)
                pending = result.get("UnprocessedItems")
                if not pending:
                    break
                time.sleep(0.05 * 2**attempt)
            else:
                raise StoreUnavailable
        self.client.delete_item(TableName=self.table_name, Key=meta_key)
