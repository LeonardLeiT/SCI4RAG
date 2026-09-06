from src.core.config import config
from src.service.document.load_document import load_document_metadata
from src.service.gragh.step3_ultra_align import run_step3

username = "administrator"
dataset_name = "leiting"

# Step 3: Align entities and enrich triplets
# Run:  python -m example.5graph.3_ultra_align

# 1.Load documents Information
pdf_files_data = load_document_metadata(username, dataset_name)
api_key = config.get_chat_config()["api_key"]

# 2.Align triplets into graph/{file_id}/03_final.json
for file_id, file_data in pdf_files_data.items():
    run_step3(username, dataset_name, file_id, api_key)
