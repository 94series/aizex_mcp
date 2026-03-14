#!/usr/bin/env python3
"""验证文件上传功能的基本结构"""

import os
import sys
from pathlib import Path

# 添加项目根目录到 Python 路径
sys.path.insert(0, str(Path(__file__).parent))

def test_imports():
    """测试所有必要的导入"""
    print("测试导入...")
    
    try:
        from src.browser.actions import UploadResult, BrowserActions
        print("  ✓ UploadResult 导入成功")
        print("  ✓ BrowserActions 导入成功")
    except Exception as e:
        print(f"  ✗ 导入失败: {e}")
        return False
    
    try:
        from src.mcp_server.schemas import UploadFileResult
        print("  ✓ UploadFileResult 导入成功")
    except Exception as e:
        print(f"  ✗ 导入失败: {e}")
        return False
    
    try:
        from src.mcp_server.server import aizex_upload_file
        print("  ✓ aizex_upload_file 导入成功")
    except Exception as e:
        print(f"  ✗ 导入失败: {e}")
        return False
    
    return True

def test_schema_definition():
    """测试 schema 定义"""
    print("\n测试 schema 定义...")
    
    try:
        from src.mcp_server.schemas import UploadFileResult
        from pydantic import ValidationError
        
        # 测试成功案例
        success_result = UploadFileResult(
            ok=True,
            state="READY",
            error=None,
            error_code=None,
            recoverable=None,
            suggested_action=None,
            message="File 'test.txt' uploaded successfully",
            file_name="test.txt",
            details=None
        )
        print("  ✓ 成功案例验证通过")
        
        # 测试失败案例
        error_result = UploadFileResult(
            ok=False,
            state="READY",
            error="File not found: /path/to/nonexistent.txt",
            error_code="UNKNOWN",
            recoverable=False,
            suggested_action="check file path and page state",
            message="Failed to upload file: File not found",
            file_name="nonexistent.txt",
            details={"error": "File not found"}
        )
        print("  ✓ 失败案例验证通过")
        
        return True
    except ValidationError as e:
        print(f"  ✗ 验证错误: {e}")
        return False
    except Exception as e:
        print(f"  ✗ 其他错误: {e}")
        return False

def test_file_exists():
    """测试测试文件是否存在"""
    print("\n测试测试文件...")
    
    test_file = "test_upload.txt"
    if os.path.exists(test_file):
        print(f"  ✓ 测试文件存在: {test_file}")
        print(f"    文件大小: {os.path.getsize(test_file)} 字节")
        return True
    else:
        print(f"  ✗ 测试文件不存在: {test_file}")
        return False

def main():
    """主函数"""
    print("=" * 60)
    print("Aizex MCP 文件上传功能验证")
    print("=" * 60)
    
    all_passed = True
    
    # 运行测试
    if not test_imports():
        all_passed = False
    
    if not test_schema_definition():
        all_passed = False
    
    if not test_file_exists():
        all_passed = False
    
    print("\n" + "=" * 60)
    if all_passed:
        print("✅ 所有基本验证通过！")
        print("\n下一步:")
        print("1. 启动 MCP 服务: python3 -m src.mcp_server.server")
        print("2. 使用 MCP Inspector 测试 aizex_upload_file 工具")
        print("3. 上传测试文件: test_upload.txt")
    else:
        print("❌ 某些验证失败，请检查代码")
    
    return 0 if all_passed else 1

if __name__ == "__main__":
    sys.exit(main())