from src.service.document.load_document import load_document_metadata
from src.service.gragh.step1_parse import run_step1

username = "administrator"
dataset_name = "leiting"

# Step 1: Parse cleaned markdown into a document tree
# Run:  python -m example.5graph.1_parse

# 1.Load documents Information
pdf_files_data = load_document_metadata(username, dataset_name)

# 2.Parse document.md into graph/{file_id}/01_tree.json
for file_id, file_data in pdf_files_data.items():
    run_step1(username, dataset_name, file_id)
