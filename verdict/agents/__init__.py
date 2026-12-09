"""The three-agent system: provider adapters, structured outputs, and the pipeline.

    provider.py   Provider interface, ChatProvider (OpenAI-compatible, JSON mode),
                  WriterProvider (existing writers), structured()
    roster.py     which model plays each role; each role's provider and decoding
    budget.py     the ask's time budget by pipeline stage
    schemas.py    strict Pydantic outputs of each agent
    context.py    what the agents may see (approved contracts, authorized schema)
    prompts.py    prompts with untrusted text kept in a delimited data block
    pipeline.py   Agent 1 + Agent 2 (independent) -> review -> checks -> run -> Agent 3
"""
