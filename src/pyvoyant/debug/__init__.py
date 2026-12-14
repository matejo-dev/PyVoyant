"""The debug profile: an interactive debugger built on debugpy (docs/tool-contract.md, "Debug profile").

Nothing in this package is imported by the observe profile, and debugpy itself is never
imported into the server's process: the server runs debugpy's adapter as a child
process and speaks the Debug Adapter Protocol to it.
"""
