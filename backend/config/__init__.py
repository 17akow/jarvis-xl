"""Configuration Manager implementation.

Loads, validates, and exposes the configuration data defined in the
root-level `/config` directory (per-category files: app, database, ai,
memory, workflow, security, logging, tools, frontend). Implements
IConfiguration (load/reload/get/validate) per INTERFACES.md §12.
Precedence order and validation rules per CONFIGURATION.md.

`/config` = configuration data. `backend/config` = the code that loads it.
"""
