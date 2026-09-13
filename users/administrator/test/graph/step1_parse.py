import json
import re
from pathlib import Path


class SectionNode:
    def __init__(self, level: int, title: str):
        self.level = level
        self.title = title
        self.content = ""
        self.children = []

    def to_dict(self):
        return {
            "level": self.level,
            "title": self.title,
            "content": self.content.strip(),
            "children": [child.to_dict() for child in self.children]
        }


def parse_markdown_to_tree(md_text: str) -> SectionNode:
    """
    Function: Parses a Markdown string into a hierarchical tree structure based on heading levels.

    Input:
    - md_text (str): The raw Markdown text to parse.

    Output:
    - root (SectionNode): The root node of the parsed document tree.
    """
    md_text = md_text.lstrip('\ufeff')
    root = SectionNode(level=0, title="Document Root")
    stack = [root]
    heading_pattern = re.compile(r'^(#+)\s+(.*)')

    for line in md_text.split('\n'):
        match = heading_pattern.match(line)
        if match:
            level = len(match.group(1))
            title = match.group(2).strip()
            new_node = SectionNode(level=level, title=title)

            while stack and stack[-1].level >= level:
                stack.pop()

            if stack:
                stack[-1].children.append(new_node)
            stack.append(new_node)
        else:
            if line.strip() or stack[-1].content:
                stack[-1].content += line + "\n"

    return root


def run_step1(username: str, dataset_name: str, file_id: str):
    """
    Function: Reads a Markdown file, extracts its hierarchical structure, and saves it as a JSON file.

    Input:
    - username (str): The username of the workspace.
    - dataset_name (str): The name of the dataset.
    - file_id (str): The unique identifier for the file directory.

    Output:
    - None (Saves the output directly to '01_tree.json').
    """
    current_dir = Path(__file__).resolve().parent
    # graph/ -> test/ -> administrator/ -> users/ -> project root
    project_root = current_dir.parent.parent.parent.parent
    source_path = project_root / "users" / username / dataset_name / "data_clean" / file_id
    # All generated products stay under graph/ as required by the standalone
    # experiment boundary; source documents are read-only inputs.
    path = current_dir / "single_papers" / file_id
    path.mkdir(parents=True, exist_ok=True)

    with open(source_path / "document.md", "r", encoding="utf-8") as f:
        tree_dict = parse_markdown_to_tree(f.read()).to_dict()

    with open(path / "01_tree.json", "w", encoding="utf-8") as f:
        json.dump(tree_dict, f, ensure_ascii=False, indent=4)

    print(f"[INFO] Step 1: Document tree saved to {path / '01_tree.json'}")
