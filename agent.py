"""
Customer Support Bot using DeepAgents

A customer support chatbot for a music store that can:
1. Help customers find songs, albums, and artists in the catalog
2. Look up customer account information

Built with DeepAgents - the agent autonomously decides which tools to use.
"""

from dotenv import load_dotenv
import os
import sqlite3
import requests
from langchain_community.utilities.sql_database import SQLDatabase
from langchain_core.tools import tool
from langsmith import Client, uuid7

from conversation_logger import ConversationLogger
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from deepagents import create_deep_agent

# Load environment variables
load_dotenv()


# Database setup
def get_engine_for_chinook_db():
    """Pull sql file, populate in-memory database, and create engine."""
    url = "https://raw.githubusercontent.com/lerocha/chinook-database/master/ChinookDatabase/DataSources/Chinook_Sqlite.sql"
    response = requests.get(url)
    sql_script = response.text

    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.executescript(sql_script)
    return create_engine(
        "sqlite://",
        creator=lambda: connection,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


engine = get_engine_for_chinook_db()
db = SQLDatabase(engine)


# Music-related tools
@tool
def get_albums_by_artist(artist: str):
    """Get albums by an artist."""
    return db.run(
        f"""
        SELECT Album.Title, Artist.Name
        FROM Album
        JOIN Artist ON Album.ArtistId = Artist.ArtistId
        WHERE Artist.Name LIKE '%{artist}%';
        """,
        include_columns=True
    )


@tool
def get_tracks_by_artist(artist: str):
    """Get songs by an artist (or similar artists)."""
    return db.run(
        f"""
        SELECT Track.Name as SongName, Artist.Name as ArtistName
        FROM Album
        LEFT JOIN Artist ON Album.ArtistId = Artist.ArtistId
        LEFT JOIN Track ON Track.AlbumId = Album.AlbumId
        WHERE Artist.Name LIKE '%{artist}%';
        """,
        include_columns=True
    )


@tool
def check_for_songs(song_title: str):
    """Check if a song exists by its name."""
    return db.run(
        f"""
        SELECT * FROM Track WHERE Name LIKE '%{song_title}%';
        """,
        include_columns=True
    )


# Customer-related tools
@tool
def get_customer_info(customer_id: int):
    """Look up customer info given their ID. ALWAYS make sure you have the customer ID before invoking this."""
    return db.run(f"SELECT * FROM Customer WHERE CustomerID = {customer_id};")


PROMPT_NAME = "system-prompt"


def _extract_text(message_content) -> str:
    """Flatten a LangChain message ``content`` to a plain string.

    Some model providers (notably OpenAI's Responses API) return ``content``
    as a list of typed blocks like ``[{"type": "text", "text": "..."}]``.
    For terminal display and the local conversation log we just want the
    user-facing text.
    """
    if isinstance(message_content, str):
        return message_content
    if isinstance(message_content, list):
        parts = []
        for block in message_content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(p for p in parts if p)
    return str(message_content)


def create_agent(prompt_version: str | None = None, prompt_name: str | None = None):
    """
    Create a DeepAgent with all tools.

    The system prompt is version-controlled in LangSmith. By default this
    pulls the LATEST commit of the prompt named ``PROMPT_NAME`` so prompt
    edits made in the LangSmith Playground are picked up automatically.
    Pass ``prompt_version`` (a commit hash or named tag) to pin a specific
    version. Pass ``prompt_name`` to point at a different LangSmith prompt
    entirely (used by experiment variants).

    Returns:
        (agent, resolved_commit_hash) - the resolved hash is the actual prompt
        version that was loaded, so callers can record exactly what ran.
    """
    client = Client()

    name = prompt_name or PROMPT_NAME
    identifier = f"{name}:{prompt_version}" if prompt_version else name
    commit = client.pull_prompt_commit(identifier)
    resolved_hash = commit.commit_hash

    prompt = client.pull_prompt(
        f"{name}:{resolved_hash}",
        include_model=True,
        secrets={"OPENAI_API_KEY": os.environ["OPENAI_API_KEY"]},
    )
    prompt_template, model = prompt.steps
    system_prompt = prompt_template.messages[0].prompt.template

    agent = create_deep_agent(
        model=model,
        tools=[
            get_albums_by_artist,
            get_tracks_by_artist,
            check_for_songs,
            get_customer_info,
        ],
        system_prompt=system_prompt,
    )

    return agent, resolved_hash


# Main entry point
if __name__ == "__main__":
    print("=== SQL Support Bot with DeepAgents ===\n")
    print("Initializing agent...\n")

    agent, prompt_version = create_agent()

    # One thread per REPL session: every turn in this CLI run is grouped
    # together under a single Thread in the LangSmith UI.
    # See: https://docs.langchain.com/langsmith/threads
    thread_id = str(uuid7())
    project = os.environ.get("LANGSMITH_PROJECT", "default")

    # Best-effort fetch of org_id so we can build a deep-linkable URL.
    org_id = None
    try:
        api_key = os.environ.get("LANGSMITH_API_KEY", "")
        api_url = os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
        r = requests.get(f"{api_url}/orgs/current", headers={"x-api-key": api_key}, timeout=5)
        if r.ok:
            org_id = r.json().get("id")
    except Exception:
        pass

    logger = ConversationLogger(
        thread_id=thread_id,
        prompt_version=prompt_version,
        langsmith_project=project,
        langsmith_org_id=org_id,
    )

    print(f"Agent ready (system prompt: {PROMPT_NAME}:{prompt_version[:8]}). Type 'quit' to exit.")
    print(f"Thread ID:  {thread_id}")
    print(f"Local log:  {logger.path}")
    print(f"LangSmith:  {logger._payload['langsmith_threads_url']}\n")

    conversation_history = []
    invoke_config = {
        "metadata": {
            "thread_id": thread_id,
            "session_type": "cli",
        }
    }

    try:
        while True:
            user_input = input("You: ")
            if user_input.lower() in ['quit', 'exit', 'q']:
                print("Goodbye!")
                break

            conversation_history.append({"role": "user", "content": user_input})
            logger.add_turn("user", user_input)

            result = agent.invoke({"messages": conversation_history}, config=invoke_config)

            if result and "messages" in result:
                ai_message = result["messages"][-1]
                raw_content = ai_message.content if hasattr(ai_message, 'content') else str(ai_message)
                ai_text = _extract_text(raw_content)

                print(f"\nAssistant: {ai_text}\n")

                conversation_history.append({"role": "assistant", "content": ai_text})
                logger.add_turn("assistant", ai_text)
    finally:
        logger.close()
        print(f"Session log saved: {logger.path}")
