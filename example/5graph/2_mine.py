from src.core.config import config
from src.service.document.load_document import load_document_metadata
from src.service.gragh.step2_mine import run_step2

username = "administrator"
dataset_name = "leiting"

# Step 2: Mine raw knowledge triplets from the document tree
# Run:  python -m example.5graph.2_mine

# 1.Load documents Information
pdf_files_data = load_document_metadata(username, dataset_name)
api_key = config.get_chat_config()["api_key"]

# 2.Extract triplets into graph/{file_id}/02_raw.json
for file_id, file_data in pdf_files_data.items():
    run_step2(username, dataset_name, file_id, api_key)
