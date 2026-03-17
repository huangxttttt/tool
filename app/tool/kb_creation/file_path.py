import os

current_dir = os.path.dirname(os.path.abspath(__file__))
download_dir = os.path.join(current_dir, 'ocr_output')
upload_dir = os.path.join(current_dir, 'upload')
output_dir = os.path.join(current_dir, 'output')
os.makedirs(upload_dir, exist_ok=True)
os.makedirs(download_dir, exist_ok=True)
os.makedirs(output_dir, exist_ok=True)
