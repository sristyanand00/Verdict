"""The three-agent system: provider adapters, structured outputs, and the pipeline.

    provider.py   Provider interface, WriterProvider (existing writers), structured()
    schemas.py    strict Pydantic outputs of each agent
    context.py    what the agents may see (approved contracts, authorized schema)
    prompts.py    prompts with untrusted text kept in a delimited data block
    pipeline.py   Agent 1 + Agent 2 (independent) -> review -> checks -> run -> Agent 3
"""
