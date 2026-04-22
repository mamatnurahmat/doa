#!/usr/bin/env python3
"""
Git Manager AI Agent - Google ADK (Agent Development Kit)
=========================================================
Agent untuk melakukan git clone repository dari organisasi GitHub
dengan single-branch mode, lalu menganalisa struktur project.

Menggunakan Google AI Studio (Gemini) API Key yang disimpan di .env

Usage:
    python agent-git.py <repo_name> [branch/tag]
    python agent-git.py gitops-k8s develop
    python agent-git.py crypner-be-digitoken-module v1.2.3

Default org: Qoin-Digital-Indonesia
Default ref: main (single-branch)
"""
import os
import sys
import json
import asyncio
import subprocess
import warnings
from textwrap import dedent

# Bypass .netrc parsing error
os.environ["NETRC"] = "/dev/null"

# Suppress warnings
warnings.filterwarnings("ignore", category=DeprecationWarning, module="authlib")
warnings.filterwarnings("ignore", category=UserWarning, module="google.adk")

from dotenv import load_dotenv

from google.adk.agents import Agent
from google.adk.runners import InMemoryRunner
from google.genai import types

# Load environment variables
load_dotenv()

# Konfigurasi default
DEFAULT_ORG = os.environ.get("GIT_ORG", "Qoin-Digital-Indonesia")

# Pastikan GOOGLE_API_KEY sudah diset
if not os.environ.get("GOOGLE_API_KEY"):
    print("❌ Error: GOOGLE_API_KEY tidak ditemukan di environment (.env).")
    print("   Silakan tambahkan: GOOGLE_API_KEY=your-api-key-here")
    sys.exit(1)

# ============================================================
# Definisi Custom Tools (Python Functions)
# ============================================================

def git_clone(repo_url: str, dest_dir: str, branch: str, single_branch: bool) -> dict:
    """Clones a git repository to a local directory.

    Args:
        repo_url: Full repository URL (e.g. 'https://github.com/Qoin-Digital-Indonesia/gitops-k8s.git')
        dest_dir: Local destination directory name for the cloned repo.
        branch: Branch or tag name to checkout (e.g. 'main', 'develop', 'v1.2.3').
        single_branch: If true, clone only the specified branch (faster, less disk usage).

    Returns:
        dict: Dictionary with 'status' and 'message' keys.
    """
    try:
        cmd = ["git", "clone", "--branch", branch]
        if single_branch:
            cmd.append("--single-branch")
        cmd.extend([repo_url, dest_dir])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            return {"status": "success", "message": f"Successfully cloned {repo_url} (branch: {branch}) to {dest_dir}"}
        else:
            return {"status": "error", "message": f"Git clone failed: {result.stderr.strip()}"}
    except subprocess.TimeoutExpired:
        return {"status": "error", "message": "Git clone timed out after 120 seconds."}
    except Exception as e:
        return {"status": "error", "message": f"Error: {e}"}


def git_clone_gh(repo_name: str, dest_dir: str, branch: str) -> dict:
    """Clones a git repository using GitHub CLI (gh). Supports SSH/HTTPS based on gh config.

    Args:
        repo_name: Short repository name with org (e.g. 'Qoin-Digital-Indonesia/gitops-k8s').
        dest_dir: Local destination directory name for the cloned repo.
        branch: Branch or tag name to checkout.

    Returns:
        dict: Dictionary with 'status' and 'message' keys.
    """
    try:
        cmd = ["gh", "repo", "clone", repo_name, dest_dir, "--", "-b", branch, "--single-branch"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            return {"status": "success", "message": f"Successfully cloned {repo_name} (branch: {branch}) to {dest_dir}"}
        else:
            return {"status": "error", "message": f"gh clone failed: {result.stderr.strip()}"}
    except FileNotFoundError:
        return {"status": "error", "message": "GitHub CLI (gh) is not installed. Please install it or use git_clone tool instead."}
    except subprocess.TimeoutExpired:
        return {"status": "error", "message": "gh clone timed out after 120 seconds."}
    except Exception as e:
        return {"status": "error", "message": f"Error: {e}"}


def git_status(work_dir: str) -> dict:
    """Shows the git status of a repository.

    Args:
        work_dir: Path to the git repository directory.

    Returns:
        dict: Dictionary with 'status', 'branch', and 'output' keys.
    """
    try:
        # Get current branch
        branch_result = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=work_dir, capture_output=True, text=True
        )
        # Get status
        status_result = subprocess.run(
            ["git", "status", "--short"],
            cwd=work_dir, capture_output=True, text=True
        )
        # Get last commit
        log_result = subprocess.run(
            ["git", "log", "-1", "--oneline"],
            cwd=work_dir, capture_output=True, text=True
        )
        return {
            "status": "success",
            "branch": branch_result.stdout.strip(),
            "changes": status_result.stdout.strip() or "(clean - no changes)",
            "last_commit": log_result.stdout.strip()
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def git_log(work_dir: str, count: int) -> dict:
    """Shows the recent git log entries.

    Args:
        work_dir: Path to the git repository directory.
        count: Number of log entries to show (max 20).

    Returns:
        dict: Dictionary with 'status' and 'log' keys.
    """
    try:
        n = min(int(count), 20)
        result = subprocess.run(
            ["git", "log", f"-{n}", "--oneline", "--decorate"],
            cwd=work_dir, capture_output=True, text=True
        )
        if result.returncode == 0:
            return {"status": "success", "log": result.stdout.strip()}
        else:
            return {"status": "error", "log": result.stderr.strip()}
    except Exception as e:
        return {"status": "error", "log": str(e)}


def git_branch_list(work_dir: str) -> dict:
    """Lists all branches (local and remote) in a repository.

    Args:
        work_dir: Path to the git repository directory.

    Returns:
        dict: Dictionary with 'status' and 'branches' keys.
    """
    try:
        result = subprocess.run(
            ["git", "branch", "-a"],
            cwd=work_dir, capture_output=True, text=True
        )
        if result.returncode == 0:
            branches = [b.strip() for b in result.stdout.strip().split("\n") if b.strip()]
            return {"status": "success", "branches": branches}
        else:
            return {"status": "error", "branches": [], "message": result.stderr.strip()}
    except Exception as e:
        return {"status": "error", "branches": [], "message": str(e)}


def git_tag_list(work_dir: str) -> dict:
    """Lists all tags in a repository.

    Args:
        work_dir: Path to the git repository directory.

    Returns:
        dict: Dictionary with 'status' and 'tags' keys.
    """
    try:
        result = subprocess.run(
            ["git", "tag", "-l", "--sort=-v:refname"],
            cwd=work_dir, capture_output=True, text=True
        )
        if result.returncode == 0:
            tags = [t.strip() for t in result.stdout.strip().split("\n") if t.strip()]
            return {"status": "success", "tags": tags}
        else:
            return {"status": "error", "tags": [], "message": result.stderr.strip()}
    except Exception as e:
        return {"status": "error", "tags": [], "message": str(e)}


def list_directory(dir_path: str) -> dict:
    """Lists all files and subdirectories in a given directory path.

    Args:
        dir_path: Path to the directory to list.

    Returns:
        dict: Dictionary with 'status' and 'entries' keys.
    """
    try:
        entries = os.listdir(dir_path)
        return {"status": "success", "entries": entries}
    except Exception as e:
        return {"status": "error", "entries": [], "message": str(e)}


def read_file(file_path: str) -> dict:
    """Reads the content of a file from the local filesystem.

    Args:
        file_path: Path to the file to read.

    Returns:
        dict: Dictionary with 'status' and 'content' keys.
    """
    try:
        with open(file_path, 'r') as f:
            content = f.read()
        return {"status": "success", "content": content}
    except Exception as e:
        return {"status": "error", "content": f"Error reading file: {e}"}


def run_shell_command(command: str, work_dir: str) -> dict:
    """Runs a shell command in a specified working directory. Only allows safe read-only commands.

    Args:
        command: The shell command to execute (e.g. 'ls -la', 'cat README.md', 'git diff').
        work_dir: Directory to run the command in.

    Returns:
        dict: Dictionary with 'status', 'stdout', and 'stderr' keys.
    """
    # Daftar command yang diizinkan (read-only / safe)
    allowed_prefixes = ["ls", "cat", "head", "tail", "wc", "find", "tree", "git log", "git diff", "git show", "git branch", "git tag", "git remote"]
    is_allowed = any(command.strip().startswith(prefix) for prefix in allowed_prefixes)

    if not is_allowed:
        return {"status": "error", "stdout": "", "stderr": f"Command '{command}' is not allowed. Only read-only commands are permitted."}

    try:
        result = subprocess.run(
            command, shell=True, cwd=work_dir,
            capture_output=True, text=True, timeout=30
        )
        return {
            "status": "success" if result.returncode == 0 else "error",
            "stdout": result.stdout.strip()[:2000],  # Limit output
            "stderr": result.stderr.strip()[:500]
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "stdout": "", "stderr": "Command timed out after 30 seconds."}
    except Exception as e:
        return {"status": "error", "stdout": "", "stderr": str(e)}


# ============================================================
# Fungsi utama untuk menjalankan Agent
# ============================================================

async def run_git_agent(repo_name: str, ref: str, org: str):
    """Menjalankan Git Manager AI Agent menggunakan Google ADK."""

    full_repo = f"{org}/{repo_name}"
    dest_dir = repo_name

    instruction = dedent(f"""\
        Kamu adalah seorang Git Repository Manager yang ahli dalam mengelola repository GitHub.

        TUGAS UTAMA: Clone repository {full_repo} dengan branch/tag '{ref}' (single-branch mode), lalu analisa strukturnya.

        Langkah-langkah WAJIB:
        1. Cek apakah folder '{dest_dir}' sudah ada menggunakan tool list_directory pada direktori '.'.
           - Jika sudah ada, JANGAN clone ulang. Langsung lanjut ke langkah 3.
           - Jika belum ada, lanjut ke langkah 2.
        2. Clone repository menggunakan tool git_clone_gh dengan repo_name='{full_repo}', dest_dir='{dest_dir}', branch='{ref}'.
           Jika git_clone_gh gagal (misalnya gh tidak tersedia), coba menggunakan tool git_clone dengan repo_url='https://github.com/{full_repo}.git', dest_dir='{dest_dir}', branch='{ref}', single_branch=true.
        3. Setelah clone berhasil atau folder sudah ada, gunakan tool git_status untuk melihat status repository di folder '{dest_dir}'.
        4. Gunakan tool list_directory untuk melihat isi folder '{dest_dir}'.
        5. Gunakan tool git_log dengan work_dir='{dest_dir}' dan count=5 untuk melihat 5 commit terakhir.
        6. Berikan laporan lengkap berisi:
           - Status clone (berhasil/sudah ada)
           - Branch/tag aktif
           - Struktur folder (daftar file/folder)
           - 5 commit terakhir
           - Ringkasan singkat tentang project berdasarkan file yang ada

        PENTING: Kamu HARUS menyelesaikan SEMUA langkah dan memberikan laporan lengkap di akhir.
    """)

    git_agent = Agent(
        name="git_manager_agent",
        model="gemini-2.5-flash",
        description="Git Repository Manager AI Agent untuk clone dan analisa repository GitHub",
        instruction=instruction,
        tools=[
            git_clone, git_clone_gh, git_status, git_log,
            git_branch_list, git_tag_list,
            list_directory, read_file, run_shell_command
        ],
    )

    runner = InMemoryRunner(agent=git_agent, app_name="git_manager")

    user_id = "git_user"
    session = await runner.session_service.create_session(
        app_name="git_manager",
        user_id=user_id
    )

    print(f"📦 Repository : {full_repo}")
    print(f"🌿 Branch/Tag : {ref}")
    print(f"📂 Dest Dir   : {dest_dir}")
    print(f"🤖 Memulai Git Manager AI Agent (Google ADK + Gemini)...\n")

    # Helper: jalankan satu putaran conversation
    def run_one_turn(message):
        responses = []
        for event in runner.run(
            user_id=user_id,
            session_id=session.id,
            new_message=message
        ):
            if hasattr(event, 'content') and event.content and hasattr(event.content, 'parts'):
                for part in event.content.parts:
                    if hasattr(part, 'function_call') and part.function_call:
                        print(f"  🔧 Memanggil tool: {part.function_call.name}({dict(part.function_call.args) if part.function_call.args else ''})")
                    if hasattr(part, 'function_response') and part.function_response:
                        print(f"  ✅ Tool response diterima: {part.function_response.name}")

            if event.is_final_response():
                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if hasattr(part, 'text') and part.text:
                            responses.append(part.text)
        return "\n".join(responses)

    # Turn 1: Kirim pesan utama
    user_msg = types.Content(
        role="user",
        parts=[types.Part.from_text(text=
            f"Clone repository '{full_repo}' dengan branch/tag '{ref}' ke folder '{dest_dir}', "
            f"lalu berikan laporan lengkap tentang repository tersebut."
        )]
    )
    final_response = run_one_turn(user_msg)

    # Cek apakah clone berhasil
    if not os.path.isdir(dest_dir):
        print(f"\n  ⚠️ Folder '{dest_dir}' belum ada. Mengirim follow-up...\n")
        followup_msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text=
                f"Clone GAGAL atau belum dilakukan. Coba clone ulang repository '{full_repo}' branch '{ref}' ke folder '{dest_dir}'. "
                f"Gunakan git_clone jika gh tidak tersedia."
            )]
        )
        followup_response = run_one_turn(followup_msg)
        if followup_response:
            final_response = (final_response or "") + "\n" + followup_response

    print("\n######################")
    print("HASIL LAPORAN:")
    if final_response:
        print(final_response)
    else:
        print("⚠️ Agent tidak menghasilkan output teks.")

    # Status akhir
    print(f"\n📋 Status:")
    if os.path.isdir(dest_dir):
        print(f"   ✅ Repository berhasil di-clone ke: {os.path.abspath(dest_dir)}")
    else:
        print(f"   ❌ Repository gagal di-clone.")


# ============================================================
# Entry Point
# ============================================================
if __name__ == "__main__":
    repo_name = None
    ref = "main"

    if len(sys.argv) < 2:
        print("❌ Error: Nama repository wajib diisi.")
        print(f"\nUsage: python agent-git.py <repo_name> [branch/tag]")
        print(f"\nContoh:")
        print(f"  python agent-git.py gitops-k8s")
        print(f"  python agent-git.py gitops-k8s develop")
        print(f"  python agent-git.py crypner-be-digitoken-module v1.2.3")
        print(f"\nDefault org: {DEFAULT_ORG}")
        print(f"Default ref: main (single-branch)")
        sys.exit(1)

    repo_name = sys.argv[1]
    if len(sys.argv) > 2:
        ref = sys.argv[2]

    try:
        asyncio.run(run_git_agent(repo_name, ref, DEFAULT_ORG))
    except KeyboardInterrupt:
        print("\n\n⚠️ Agent dihentikan oleh pengguna (Ctrl+C).")
    except Exception as e:
        print(f"\n❌ Error saat menjalankan agent:")
        print(f"   Tipe  : {type(e).__name__}")
        print(f"   Pesan : {e}")
        print(f"\n💡 Tips Troubleshooting:")
        if "API_KEY" in str(e) or "api_key" in str(e) or "403" in str(e):
            print(f"   → Pastikan GOOGLE_API_KEY sudah benar di file .env")
            print(f"   → Dapatkan API key di: https://aistudio.google.com/apikey")
        elif "429" in str(e) or "quota" in str(e).lower():
            print(f"   → Anda mungkin terkena rate limit. Tunggu beberapa saat dan coba lagi.")
        elif "model" in str(e).lower():
            print(f"   → Model mungkin tidak tersedia. Coba ganti model di agent-git.py.")
        else:
            print(f"   → Cek koneksi internet Anda.")
            print(f"   → Pastikan git dan/atau gh (GitHub CLI) terinstall.")
            print(f"   → Pastikan dependensi terinstall: pip install google-adk python-dotenv")
