# app/nodes/schema_retrieval_node.py

from app.schemas.state import Text2SQLState
from app.services.schema_service import SchemaService


def schema_retrieval_node(state: Text2SQLState) -> dict:
    schema_service = SchemaService(state["datasource_id"])

    result = schema_service.search_relevant_schema(
        datasource_id=state["datasource_id"],
        question=state["question"],
        metrics=state.get("metrics", []),
        dimensions=state.get("dimensions", []),
        filters=state.get("filters", {}),
    )

    return result
