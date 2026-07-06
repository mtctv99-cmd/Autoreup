# Original User Request

## Initial Request — 2026-06-24T16:05:26Z

# Teamwork Project Prompt — Draft

Conduct a comprehensive, line-by-line code and logic review of the `sever` directory (the Python backend) and generate a detailed audit report.

Working directory: /media/reup/Data_sv3/SVRV/sever_v2
Integrity mode: development

## Requirements

### R1. Comprehensive Analysis
Review the architecture, pipeline logic, state management, and performance of the `sever` codebase. Look for bugs, technical debt, and logical flaws across all major components (`api`, `core`, `workers`, `control`, `recovery`).

### R2. Unified Report Format
Produce a single, comprehensive Markdown report named `sever_code_review_report.md`. The report must group findings by module/file and categorize each issue by severity (Critical, High, Medium, Low, Optimization).

### R3. Exact Citations
Every finding, issue, or suggestion in the report must cite the exact file path and line number(s) it refers to, using standard Markdown links. 

## Acceptance Criteria

### Delivery
- [ ] The final output is a single Markdown file named `sever_code_review_report.md` saved in the workspace.

### Completeness
- [ ] The report contains dedicated analysis sections for at least the `api`, `core`, `workers`, and `control` modules.
- [ ] Findings are clearly categorized by severity.

### Verifiability
- [ ] Every identified issue includes a valid, verifiable file path and line number reference (e.g., `sever/core/contracts.py:L45`).
