from src.service.document.load_document import load_document_metadata
from src.service.gragh.step4_visualize import run_step4

username = "administrator"
dataset_name = "leiting"

# Step 4: Visualize the aligned knowledge graph
# Run:  python -m example.5graph.4_visualize

# 1.Load documents Information
pdf_files_data = load_document_metadata(username, dataset_name)

# 2.Render graph/{file_id}/final_graph.html
for file_id, file_data in pdf_files_data.items():
    run_step4(username, dataset_name, file_id)
