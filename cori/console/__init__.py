"""The Cori console: what the React app (web/) and Cori's chat agent read.

Everything here is read from the database and the compiled review graph at
request time; nothing about the agents is hard-coded except the two upload
steps, which live in plain code (``cori.service.process``) rather than in the
LangGraph graph.
"""
