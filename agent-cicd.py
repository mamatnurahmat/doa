#!/usr/bin/env python3
"""
DevOps AI Agent - Google ADK (Agent Development Kit) Version
============================================================
Agent untuk generate docker-compose.yml, Makefile, dan README-CICD.md
berdasarkan analisa Dockerfile dan cicd/cicd.json dari project target.

Menggunakan Google AI Studio (Gemini) API Key yang disimpan di .env
"""
import os
import sys
import json
import asyncio
import warnings
from textwrap import dedent

# Bypass .netrc parsing error (file ~/.netrc bisa menyebabkan error parsing)
os.environ["NETRC"] = "/dev/null"

# Suppress deprecation warning dari authlib
warnings.filterwarnings("ignore", category=DeprecationWarning, module="authlib")
warnings.filterwarnings("ignore", category=UserWarning, module="google.adk")

from dotenv import load_dotenv

from google.adk.agents import Agent
from google.adk.runners import InMemoryRunner
from google.genai import types

# Load environment variables
load_dotenv()

# Pastikan GOOGLE_API_KEY sudah diset (Google AI Studio API Key)
if not os.environ.get("GOOGLE_API_KEY"):
    print("❌ Error: GOOGLE_API_KEY tidak ditemukan di environment (.env).")
    print("   Silakan tambahkan: GOOGLE_API_KEY=your-api-key-here")
    sys.exit(1)

# ============================================================
# Definisi Custom Tools (Python Functions)
# ADK akan otomatis membungkusnya sebagai FunctionTool
# ============================================================

def read_file(file_path: str) -> dict:
    """Reads the content of a file from the local filesystem.

    Args:
        file_path: Path to the file to read (e.g. 'project/Dockerfile', 'project/cicd/cicd.json')

    Returns:
        dict: Dictionary with 'status' and 'content' keys.
    """
    try:
        with open(file_path, 'r') as f:
            content = f.read()
        return {"status": "success", "content": content}
    except Exception as e:
        return {"status": "error", "content": f"Error reading file: {e}"}


def write_file(file_path: str, content: str) -> dict:
    """Writes content to a file on the local filesystem. Creates directories if they don't exist.

    Args:
        file_path: Path where the file should be written (e.g. 'project/docker-compose-generated.yml')
        content: The full text content to write into the file.

    Returns:
        dict: Dictionary with 'status' and 'message' keys.
    """
    try:
        dir_name = os.path.dirname(os.path.abspath(file_path))
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        with open(file_path, 'w') as f:
            f.write(content)
        return {"status": "success", "message": f"Successfully wrote to {file_path}"}
    except Exception as e:
        return {"status": "error", "message": f"Error writing file: {e}"}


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


# Template docker-compose TANPA args (args akan di-generate dinamis oleh agent)
_DOCKER_COMPOSE_TEMPLATE = (
    'services:\n'
    '  <IMAGE>:\n'
    '    build:\n'
    '      context: .\n'
    '      dockerfile: Dockerfile\n'
    '      platforms:\n'
    '        - linux/amd64\n'
    '    image: ${ORG_REGISTRY}/<IMAGE>:${IMAGE_TAG:-local}\n'
    '    ports:\n'
    '      - "${PORT:-<PORT>}:<PORT>"\n'
    '    environment:\n'
    '      - NODE_ENV=${NODE_ENV:-production}\n'
)


def parse_dockerfile_args(file_path: str) -> dict:
    """Parses a Dockerfile and extracts all ARG declarations (non-commented lines only).
    Returns a list of ARG names and their default values (if any).

    Args:
        file_path: Path to the Dockerfile to parse.

    Returns:
        dict: Dictionary with 'status' and 'args' keys. Each arg is a dict with 'name' and 'default'.
    """
    import re
    try:
        with open(file_path, 'r') as f:
            lines = f.readlines()

        args = []
        for line in lines:
            stripped = line.strip()
            # Skip commented lines
            if stripped.startswith('#'):
                continue
            # Match ARG declarations: ARG NAME or ARG NAME=default
            match = re.match(r'^ARG\s+(\w+)(?:\s*=\s*(.*))?$', stripped)
            if match:
                arg_name = match.group(1)
                arg_default = match.group(2) if match.group(2) is not None else None
                args.append({"name": arg_name, "default": arg_default})

        return {"status": "success", "args": args}
    except Exception as e:
        return {"status": "error", "args": [], "message": str(e)}


def generate_docker_compose(image_name: str, port: str, dockerfile_path: str) -> dict:
    """Generates a complete docker-compose.yml content by combining the template with
    actual project values. Automatically detects ARGs from the Dockerfile and adds them.
    ARG default values are resolved from cicd/cicd.json when available (e.g. PORT, PORT2).

    Args:
        image_name: The IMAGE name from cicd.json (e.g. 'plus-be-snapbiinterface-manager').
        port: The PORT from cicd.json (e.g. '2327').
        dockerfile_path: Path to the Dockerfile to parse for ARG declarations.

    Returns:
        dict: Dictionary with 'status' and 'content' keys. Content is the final docker-compose.yml.
    """
    import re
    try:
        # Start with template
        content = _DOCKER_COMPOSE_TEMPLATE.replace('<IMAGE>', image_name).replace('<PORT>', port)

        # Load cicd.json to use as default values for matching ARGs
        cicd_data = {}
        project_dir = os.path.dirname(os.path.abspath(dockerfile_path))
        cicd_json_path = os.path.join(project_dir, 'cicd', 'cicd.json')
        if os.path.isfile(cicd_json_path):
            with open(cicd_json_path, 'r') as f:
                cicd_data = json.load(f)

        # Parse Dockerfile for ARGs
        with open(dockerfile_path, 'r') as f:
            lines = f.readlines()

        args = []
        seen_args = set()
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('#'):
                continue
            match = re.match(r'^ARG\s+(\w+)(?:\s*=\s*(.*))?$', stripped)
            if match:
                arg_name = match.group(1)
                # Skip duplicate ARG declarations
                if arg_name in seen_args:
                    continue
                seen_args.add(arg_name)
                arg_default = match.group(2) if match.group(2) is not None else None
                args.append({"name": arg_name, "default": arg_default})

        # Add args section if there are ARGs in Dockerfile
        if args:
            args_section = '      args:\n'
            for arg in args:
                if arg['default']:
                    # ARG has explicit default in Dockerfile — use it
                    default_val = arg['default']
                elif arg['name'] in cicd_data:
                    # ARG matches a key in cicd.json — use cicd.json value
                    default_val = cicd_data[arg['name']]
                else:
                    # Fallback: use lowercase arg name as placeholder
                    default_val = arg['name'].lower()
                args_section += f'        - {arg["name"]}=${{{arg["name"]}:-{default_val}}}\n'
            # Insert args after platforms line
            content = content.replace(
                '        - linux/amd64\n',
                '        - linux/amd64\n' + args_section
            )

        return {"status": "success", "content": content}
    except Exception as e:
        return {"status": "error", "content": "", "message": str(e)}


def generate_makefile(image_name: str, compose_filename: str, dockerfile_path: str) -> dict:
    """Generates a complete Makefile with variables from cicd.json and Dockerfile ARG passthrough.

    The Makefile will:
    1. Declare all cicd.json key-values as Makefile variables
    2. Auto-detect BRANCH from git if not in cicd.json
    3. Pass all Dockerfile ARGs as env vars to docker compose commands

    Args:
        image_name: The IMAGE name from cicd.json (e.g. 'plus-be-snapbiinterface-manager').
        compose_filename: The docker-compose filename (e.g. 'docker-compose.yml').
        dockerfile_path: Path to the Dockerfile to parse for ARG declarations.

    Returns:
        dict: Dictionary with 'status' and 'content' keys. Content is the final Makefile.
    """
    import re
    try:
        # Load cicd.json
        cicd_data = {}
        project_dir = os.path.dirname(os.path.abspath(dockerfile_path))
        cicd_json_path = os.path.join(project_dir, 'cicd', 'cicd.json')
        if os.path.isfile(cicd_json_path):
            with open(cicd_json_path, 'r') as f:
                cicd_data = json.load(f)

        # Parse Dockerfile ARGs (unique only)
        with open(dockerfile_path, 'r') as f:
            lines = f.readlines()
        dockerfile_args = []
        seen_args = set()
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('#'):
                continue
            match = re.match(r'^ARG\s+(\w+)(?:\s*=\s*(.*))?$', stripped)
            if match:
                arg_name = match.group(1)
                if arg_name not in seen_args:
                    seen_args.add(arg_name)
                    dockerfile_args.append(arg_name)

        # === Build Makefile content ===
        mk = []

        # Header: standard vars
        mk.append('ORG_REGISTRY=loyaltolpi')
        mk.append(f'IMAGE_NAME={image_name}')
        mk.append('# Get tag if exactly on a tag, otherwise get 7-char commit hash')
        mk.append('IMAGE_TAG=$(shell git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD)')
        mk.append('ENV?=staging')
        mk.append('')

        # cicd.json vars (skip IMAGE — already mapped to IMAGE_NAME)
        cicd_vars_written = set()
        if cicd_data:
            mk.append('# Variables from cicd/cicd.json')
            for key, val in cicd_data.items():
                if key == 'IMAGE':
                    continue  # already IMAGE_NAME
                mk.append(f'{key}={val}')
                cicd_vars_written.add(key)
            mk.append('')

        # BRANCH auto-detect (if not in cicd.json and used in Dockerfile)
        if 'BRANCH' in dockerfile_args and 'BRANCH' not in cicd_vars_written:
            mk.append('# Auto-detect branch from git')
            mk.append('BRANCH?=$(shell git branch --show-current)')
            cicd_vars_written.add('BRANCH')
            mk.append('')

        # Build the env passthrough string for docker compose commands
        # Always pass: ORG_REGISTRY, IMAGE_TAG, BUILD_ENV
        base_env_parts = [
            'ORG_REGISTRY=$(ORG_REGISTRY)',
            'IMAGE_TAG=$(IMAGE_TAG)',
            'BUILD_ENV=$(ENV)',
        ]
        # Pass Dockerfile ARG vars that we have as Makefile variables
        for arg_name in dockerfile_args:
            if arg_name in cicd_vars_written:
                base_env_parts.append(f'{arg_name}=$({arg_name})')
        compose_env = ' '.join(base_env_parts)

        # PHONY
        mk.append('.PHONY: staging production build release run deploy release-staging release-production run-staging run-production deploy-staging deploy-production')
        mk.append('')

        # Full flow targets
        mk.append('# Usage: make staging OR make production (Full Flow: Build -> Release -> Deploy)')
        mk.append('staging:')
        mk.append('\t@$(MAKE) build ENV=staging')
        mk.append('\t@$(MAKE) release ENV=staging')
        mk.append('\t@$(MAKE) deploy ENV=staging')
        mk.append('')
        mk.append('production:')
        mk.append('\t@$(MAKE) build ENV=production')
        mk.append('\t@$(MAKE) release ENV=production')
        mk.append('\t@$(MAKE) deploy ENV=production')
        mk.append('')

        # Build
        mk.append('# Usage: make build ENV=staging')
        mk.append('build:')
        mk.append(f'\t@echo "Building $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"')
        mk.append(f'\t{compose_env} docker compose -f {compose_filename} build')
        mk.append('')

        # Release
        mk.append('# Usage: make release ENV=staging')
        mk.append('release:')
        mk.append(f'\t@echo "Pushing $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"')
        mk.append(f'\t{compose_env} docker compose -f {compose_filename} push')
        mk.append('')

        # Run
        mk.append('# Usage: make run ENV=staging')
        mk.append('run:')
        mk.append(f'\t@echo "Running $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"')
        mk.append(f'\t{compose_env} docker compose -f {compose_filename} up')
        mk.append('')

        # Helpers
        mk.append('# Helpers')
        mk.append('release-staging:')
        mk.append('\t$(MAKE) release ENV=staging')
        mk.append('')
        mk.append('release-production:')
        mk.append('\t$(MAKE) release ENV=production')
        mk.append('')
        mk.append('run-staging:')
        mk.append('\t$(MAKE) run ENV=staging')
        mk.append('')
        mk.append('run-production:')
        mk.append('\t$(MAKE) run ENV=production')
        mk.append('')

        # Deploy
        mk.append('# Usage: make deploy ENV=staging')
        mk.append('deploy:')
        mk.append('\t@chmod +x deploy.sh')
        mk.append('\t@echo "Deploying $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"')
        mk.append('\t./deploy.sh $(IMAGE_NAME) $(ENV) $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)')
        mk.append('')
        mk.append('deploy-staging:')
        mk.append('\t$(MAKE) deploy ENV=staging')
        mk.append('')
        mk.append('deploy-production:')
        mk.append('\t$(MAKE) deploy ENV=production')
        mk.append('')

        content = '\n'.join(mk)
        return {"status": "success", "content": content}
    except Exception as e:
        return {"status": "error", "content": "", "message": str(e)}


def get_docker_compose_template() -> dict:
    """Returns the base docker-compose.yml template for CI/CD projects.
    The template contains angle-bracket placeholders that must be replaced:
    - Replace all occurrences of <IMAGE> with the IMAGE value from cicd.json
    - Replace all occurrences of <PORT> with the PORT value from cicd.json
    IMPORTANT: Do NOT modify any dollar-sign variables. Those must remain as-is.

    NOTE: This template does NOT include build args. You must use parse_dockerfile_args
    to find what ARGs exist in the Dockerfile, and then add an 'args:' section under 'build:'
    ONLY for ARGs that are actually declared in the Dockerfile.
    Format for each arg line:  '        - ARG_NAME=dollar-sign-open-brace ARG_NAME colon-dash default close-brace'

    Returns:
        dict: Dictionary with 'status' and 'template' keys.
    """
    return {"status": "success", "template": _DOCKER_COMPOSE_TEMPLATE}


_MAKEFILE_TEMPLATE = (
    'ORG_REGISTRY=loyaltolpi\n'
    'IMAGE_NAME=<IMAGE>\n'
    '# Get tag if exactly on a tag, otherwise get 7-char commit hash\n'
    'IMAGE_TAG=$(shell git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD)\n'
    'ENV?=staging\n'
    '\n'
    '.PHONY: staging production build release run deploy release-staging release-production run-staging run-production deploy-staging deploy-production\n'
    '\n'
    '# Usage: make staging OR make production (Full Flow: Build -> Release -> Deploy)\n'
    'staging:\n'
    '\t@$(MAKE) build ENV=staging\n'
    '\t@$(MAKE) release ENV=staging\n'
    '\t@$(MAKE) deploy ENV=staging\n'
    '\n'
    'production:\n'
    '\t@$(MAKE) build ENV=production\n'
    '\t@$(MAKE) release ENV=production\n'
    '\t@$(MAKE) deploy ENV=production\n'
    '\n'
    '# Usage: make build ENV=staging\n'
    'build:\n'
    '\t@echo "Building $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"\n'
    '\tORG_REGISTRY=$(ORG_REGISTRY) IMAGE_NAME=$(IMAGE_NAME) IMAGE_TAG=$(IMAGE_TAG) BUILD_ENV=$(ENV) docker compose -f docker-compose-generated.yml build\n'
    '\n'
    '# Usage: make release ENV=staging\n'
    'release:\n'
    '\t@echo "Pushing $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"\n'
    '\tORG_REGISTRY=$(ORG_REGISTRY) IMAGE_NAME=$(IMAGE_NAME) IMAGE_TAG=$(IMAGE_TAG) BUILD_ENV=$(ENV) docker compose -f docker-compose-generated.yml push\n'
    '\n'
    '# Usage: make run ENV=staging\n'
    'run:\n'
    '\t@echo "Running $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"\n'
    '\tORG_REGISTRY=$(ORG_REGISTRY) IMAGE_NAME=$(IMAGE_NAME) IMAGE_TAG=$(IMAGE_TAG) BUILD_ENV=$(ENV) docker compose -f docker-compose-generated.yml up\n'
    '\n'
    '# Helpers\n'
    'release-staging:\n'
    '\t$(MAKE) release ENV=staging\n'
    '\n'
    'release-production:\n'
    '\t$(MAKE) release ENV=production\n'
    '\n'
    'run-staging:\n'
    '\t$(MAKE) run ENV=staging\n'
    '\n'
    'run-production:\n'
    '\t$(MAKE) run ENV=production\n'
    '\n'
    '# Usage: make deploy ENV=staging\n'
    'deploy:\n'
    '\t@chmod +x deploy.sh\n'
    '\t@echo "Deploying $(ENV) image: $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)"\n'
    '\t./deploy.sh $(IMAGE_NAME) $(ENV) $(ORG_REGISTRY)/$(IMAGE_NAME):$(IMAGE_TAG)\n'
    '\n'
    'deploy-staging:\n'
    '\t$(MAKE) deploy ENV=staging\n'
    '\n'
    'deploy-production:\n'
    '\t$(MAKE) deploy ENV=production\n'
)


def get_makefile_template() -> dict:
    """Returns the standard Makefile template for CI/CD automation.
    The template contains angle-bracket placeholder that must be replaced:
    - Replace all occurrences of <IMAGE> with the IMAGE value from cicd.json
    IMPORTANT: Do NOT modify any dollar-sign variables. Those must remain as-is.

    Returns:
        dict: Dictionary with 'status' and 'template' keys.
    """
    return {"status": "success", "template": _MAKEFILE_TEMPLATE}


# ============================================================
# Fungsi utama untuk menjalankan Agent
# ============================================================

async def run_devops_agent(target_dir: str):
    """Menjalankan DevOps AI Agent menggunakan Google ADK."""

    # Tentukan nama file output: jika file asli sudah exist, gunakan suffix -generated
    dc_original = os.path.join(target_dir, "docker-compose.yml")
    mk_original = os.path.join(target_dir, "Makefile")

    dc_output = "docker-compose-generated.yml" if os.path.isfile(dc_original) else "docker-compose.yml"
    mk_output = "Makefile-generated" if os.path.isfile(mk_original) else "Makefile"
    readme_output = "README-CICD.md"

    print(f"📝 Output filenames:")
    print(f"   docker-compose → {dc_output} {'(file asli sudah ada)' if dc_output.endswith('-generated.yml') else '(baru)'}")
    print(f"   Makefile       → {mk_output} {'(file asli sudah ada)' if mk_output.endswith('-generated') else '(baru)'}")
    print(f"   README         → {readme_output}\n")

    instruction = dedent(f"""\
        Kamu adalah seorang Senior DevOps Engineer yang ahli dalam infrastruktur Docker dan kontainerisasi.

        TUGAS UTAMA: Kamu HARUS membuat TIGA file untuk project {target_dir}. JANGAN berhenti sebelum ketiga file ditulis.

        Langkah-langkah WAJIB (selesaikan SEMUA, HARUS menggunakan tools):

        STEP 1: Baca metadata project.
        - Gunakan tool read_file untuk membaca '{target_dir}/cicd/cicd.json'.
        - Catat nilai IMAGE dan PORT dari JSON.

        STEP 2: Generate docker-compose.yml.
        - Gunakan tool generate_docker_compose dengan image_name=IMAGE, port=PORT, dockerfile_path='{target_dir}/Dockerfile'.
        - Tool akan mengembalikan content yang sudah lengkap.
        - Gunakan tool write_file untuk menyimpan content tersebut ke '{target_dir}/{dc_output}'.

        STEP 3: Generate Makefile.
        - Gunakan tool generate_makefile dengan image_name=IMAGE, compose_filename='{dc_output}', dockerfile_path='{target_dir}/Dockerfile'.
        - Tool akan mengembalikan content yang sudah lengkap (termasuk variabel dari cicd.json).
        - Gunakan tool write_file untuk menyimpan content tersebut ke '{target_dir}/{mk_output}'.

        STEP 4: Generate README-CICD.md.
        - Buat README-CICD.md berisi panduan singkat: Prerequisites, Build, Release, Deploy.
        - Gunakan nama file {dc_output} dan {mk_output} dalam panduan.
        - Gunakan tool write_file untuk menyimpan ke '{target_dir}/{readme_output}'.

        STEP 5: Konfirmasi.
        - Tulis pesan konfirmasi bahwa TIGA file berhasil dibuat.

        ATURAN PENTING:
        - Kamu WAJIB memanggil write_file TIGA KALI (untuk {dc_output}, {mk_output}, {readme_output}).
        - JANGAN hanya menampilkan isi file sebagai teks. SELALU gunakan tool write_file.
        - Kamu BELUM selesai sampai TIGA file ditulis.
    """)

    # Inisialisasi Agent dengan Google ADK
    devops_agent = Agent(
        name="devops_agent",
        model="gemini-2.5-flash",  # Menggunakan Gemini model dari Google AI Studio
        description="Senior DevOps Engineer AI Agent untuk generate konfigurasi CI/CD",
        instruction=instruction,
        tools=[read_file, write_file, list_directory, parse_dockerfile_args,
               generate_docker_compose, generate_makefile,
               get_docker_compose_template, get_makefile_template],
    )

    # Jalankan Agent menggunakan InMemoryRunner
    runner = InMemoryRunner(agent=devops_agent, app_name="devops_cicd_generator")

    user_id = "devops_user"
    session = await runner.session_service.create_session(
        app_name="devops_cicd_generator",
        user_id=user_id
    )

    print(f"📦 Target directory: {target_dir}")
    print(f"🤖 Memulai DevOps AI Agent (Google ADK + Gemini)...\n")

    # Helper: jalankan satu putaran conversation
    def run_one_turn(message):
        responses = []
        event_count = 0
        for event in runner.run(
            user_id=user_id,
            session_id=session.id,
            new_message=message
        ):
            event_count += 1
            # Tampilkan progres tool calls
            if hasattr(event, 'content') and event.content and hasattr(event.content, 'parts'):
                for part in event.content.parts:
                    if hasattr(part, 'function_call') and part.function_call:
                        args_str = dict(part.function_call.args) if part.function_call.args else ''
                        # Truncate long args for display
                        args_display = str(args_str)
                        if len(args_display) > 200:
                            args_display = args_display[:200] + '...'
                        print(f"  🔧 Memanggil tool: {part.function_call.name}({args_display})")
                    if hasattr(part, 'function_response') and part.function_response:
                        resp_name = part.function_response.name
                        resp_str = str(part.function_response.response) if hasattr(part.function_response, 'response') else ''
                        status = 'OK' if 'success' in resp_str else 'CHECK'
                        print(f"  ✅ Tool response: {resp_name} [{status}]")

            # Kumpulkan semua teks
            if event.is_final_response():
                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if hasattr(part, 'text') and part.text:
                            responses.append(part.text)
                        elif hasattr(part, 'function_call') and part.function_call:
                            print(f"  ⚠️ Final response masih berisi function_call: {part.function_call.name} (tidak dieksekusi)")
                else:
                    print(f"  ⚠️ Final response tanpa content/parts")

        print(f"  📊 Total events: {event_count}")
        return "\n".join(responses)

    # Turn 1: Kirim pesan utama
    user_msg = types.Content(
        role="user",
        parts=[types.Part.from_text(text=
            f"Jalankan SEMUA langkah untuk project '{target_dir}'. "
            f"Kamu HARUS menulis TIGA file: {dc_output}, {mk_output}, dan {readme_output}. "
            f"Jangan berhenti sebelum ketiga file ditulis."
        )]
    )
    final_response = run_one_turn(user_msg)

    # Cek apakah ketiga file sudah dibuat, jika belum kirim follow-up
    expected_files = [
        os.path.join(target_dir, dc_output),
        os.path.join(target_dir, mk_output),
        os.path.join(target_dir, readme_output),
    ]
    missing = [f for f in expected_files if not os.path.isfile(f)]

    if missing:
        missing_names = ", ".join(os.path.basename(f) for f in missing)
        print(f"\n  ⚠️ Agent belum membuat: {missing_names}. Mengirim follow-up...\n")
        followup_msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text=
                f"Kamu BELUM selesai. File yang belum dibuat: {missing_names}. "
                f"Lanjutkan dari langkah yang belum dikerjakan. "
                f"Gunakan tool yang diperlukan untuk menyelesaikan SEMUA file."
            )]
        )
        followup_response = run_one_turn(followup_msg)
        if followup_response:
            final_response = (final_response or "") + "\n" + followup_response

    # Cek sekali lagi
    still_missing = [f for f in expected_files if not os.path.isfile(f)]
    if still_missing:
        missing_names = ", ".join(os.path.basename(f) for f in still_missing)
        print(f"\n  ⚠️ Masih belum dibuat: {missing_names}. Mengirim follow-up terakhir...\n")
        followup_msg2 = types.Content(
            role="user",
            parts=[types.Part.from_text(text=
                f"File berikut MASIH belum ada: {missing_names}. Buat dan tulis sekarang."
            )]
        )
        followup_response2 = run_one_turn(followup_msg2)
        if followup_response2:
            final_response = (final_response or "") + "\n" + followup_response2

    print("\n######################")
    print("HASIL:")
    if final_response:
        print(final_response)

    # Laporan akhir
    print("\n📋 Status File:")
    for f in expected_files:
        status = "✅ Berhasil" if os.path.isfile(f) else "❌ Gagal"
        print(f"   {status}: {f}")


# ============================================================
# Entry Point
# ============================================================
if __name__ == "__main__":
    target_dir = "crypner-be-digitoken-module"
    if len(sys.argv) > 1:
        target_dir = sys.argv[1]

    # Validasi folder target
    if not os.path.isdir(target_dir):
        print(f"❌ Error: Direktori '{target_dir}' tidak ditemukan!")
        print(f"   Pastikan Anda menjalankan script dari direktori yang benar.")
        print(f"   Contoh: python devops_agent.py crypner-be-digitoken-module")
        sys.exit(1)

    dockerfile_path = os.path.join(target_dir, "Dockerfile")
    cicd_path = os.path.join(target_dir, "cicd", "cicd.json")

    if not os.path.isfile(dockerfile_path):
        print(f"❌ Error: File '{dockerfile_path}' tidak ditemukan!")
        print(f"   Folder target harus memiliki Dockerfile.")
        sys.exit(1)

    if not os.path.isfile(cicd_path):
        print(f"❌ Error: File '{cicd_path}' tidak ditemukan!")
        print(f"   Folder target harus memiliki cicd/cicd.json.")
        sys.exit(1)

    try:
        asyncio.run(run_devops_agent(target_dir))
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
            print(f"   → Model mungkin tidak tersedia. Coba ganti model di devops_agent.py (baris Agent definition).")
        else:
            print(f"   → Cek koneksi internet Anda.")
            print(f"   → Pastikan semua dependensi terinstall: pip install google-adk python-dotenv")
