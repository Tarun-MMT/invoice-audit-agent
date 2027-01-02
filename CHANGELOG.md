# Changelog

## Unreleased

- Removed ChromaDB and replaced it with a local persistent cosine-similarity store.
- Removed direct Pillow usage and use PyMuPDF for image validation and rendering.
- Improved startup resilience when Gemini contract indexing is unavailable.
- Fixed Docker health-check and persistent data path configuration.
- Added a sample environment configuration file.
