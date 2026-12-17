"""元数据读取服务测试。"""

import os
import shutil
import tempfile
import unittest

from DITWorkstation.Services.metadata_service import MetadataService


class TestMetadataService(unittest.TestCase):
    def setUp(self):
        self.service = MetadataService()
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_read_basic_metadata(self):
        file_path = os.path.join(self.temp_dir, "test_file.cr2")
        with open(file_path, "wb") as file_obj:
            file_obj.write(os.urandom(2048))
        metadata = self.service.read_metadata(file_path)
        self.assertEqual(metadata.file_name, "test_file.cr2")
        self.assertEqual(metadata.file_type, ".cr2")
        self.assertEqual(metadata.file_size, 2048)
        self.assertEqual(metadata.file_path, file_path)

    def test_batch_read_metadata(self):
        files = []
        for index in range(3):
            file_path = os.path.join(self.temp_dir, f"file_{index}.nef")
            with open(file_path, "wb") as file_obj:
                file_obj.write(os.urandom(1024 * (index + 1)))
            files.append(file_path)
        results = self.service.batch_read_metadata(files)
        self.assertEqual(len(results), 3)
        for index, metadata in enumerate(results):
            self.assertEqual(metadata.file_size, 1024 * (index + 1))


if __name__ == "__main__":
    unittest.main()
