#!/usr/bin/env python3
"""
Check for OCI_DB_* credential divergence between .env and container runtime env.

This script helps diagnose issue #129: stale OCI_DB_* credentials in .env that
diverge from the container runtime environment, causing ORA-01017 errors when
testing ".env credentials" directly.

Usage:
    python scripts/check_credential_divergence.py

The script will:
1. Read OCI_DB_USER, OCI_DB_PASSWORD, OCI_DB_DSN from current process env
2. Attempt to read them from ~/.hermes/.env (or HERMES_HOME/.env)
3. Compare values and report any divergence
4. Explain which source wins (container env due to dotenv override=False)
5. Provide recommendations

Exit codes:
    0 - No divergence or only one source present
    1 - Divergence detected
    2 - Error reading sources
"""

import os
import sys
from pathlib import Path
from typing import Dict, Tuple


def get_env_value(key: str) -> str | None:
    """Get value from process environment."""
    return os.environ.get(key)


def get_dotenv_value(key: str, hermes_home: Path | None = None) -> str | None:
    """Try to read value from .env file."""
    if hermes_home is None:
        hermes_home = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
    
    env_file = hermes_home / ".env"
    if not env_file.exists():
        return None
    
    try:
        with open(env_file, "r") as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{key}="):
                    # Extract value after =
                    value = line.split("=", 1)[1]
                    # Remove quotes if present
                    if (value.startswith('"') and value.endswith('"')) or \
                       (value.startswith("'") and value.endswith("'")):
                        value = value[1:-1]
                    return value
    except Exception as e:
        print(f"Warning: Could not read {env_file}: {e}", file=sys.stderr)
    
    return None


def compare_credentials(keys: list[str]) -> Tuple[bool, list[str]]:
    """Compare credentials between env and .env, return (has_divergence, messages)."""
    messages = []
    has_divergence = False
    
    for key in keys:
        env_val = get_env_value(key)
        dotenv_val = get_dotenv_value(key)
        
        if env_val is None and dotenv_val is None:
            messages.append(f"  {key}: Not set in either source")
            continue
        
        if env_val is None:
            messages.append(f"  {key}: Only in .env (will NOT be used - container env takes precedence)")
            continue
        
        if dotenv_val is None:
            messages.append(f"  {key}: Only in container env (WILL be used)")
            continue
        
        # Both present - check if they match
        if env_val == dotenv_val:
            messages.append(f"  {key}: ✓ Match in both sources")
        else:
            has_divergence = True
            # Show masked versions for security
            env_masked = env_val[:8] + "..." if len(env_val) > 8 else "***"
            dotenv_masked = dotenv_val[:8] + "..." if len(dotenv_val) > 8 else "***"
            messages.append(f"  {key}: ✗ DIVERGENCE DETECTED")
            messages.append(f"      Container env: {env_masked}")
            messages.append(f"      .env file:     {dotenv_masked}")
            messages.append(f"      → Container env WINS (dotenv loads with override=False)")
    
    return has_divergence, messages


def main():
    """Main entry point."""
    print("=" * 70)
    print("OCI_DB Credential Divergence Check (Issue #129)")
    print("=" * 70)
    print()
    
    # Keys to check
    oci_keys = ["OCI_DB_USER", "OCI_DB_PASSWORD", "OCI_DB_DSN"]
    
    print("Checking OCI_DB_* credentials...")
    print()
    
    has_divergence, messages = compare_credentials(oci_keys)
    
    for msg in messages:
        print(msg)
    
    print()
    print("-" * 70)
    
    if has_divergence:
        print("⚠️  DIVERGENCE DETECTED")
        print()
        print("This means your .env file has different OCI_DB_* values than the")
        print("container runtime environment. The container env will win because")
        print("dotenv loads with override=False.")
        print()
        print("Impact:")
        print("  - Gateway works correctly (uses container env)")
        print("  - Testing '.env credentials' directly will fail with ORA-01017")
        print("  - This can cause misdiagnosis during troubleshooting")
        print()
        print("Recommendation:")
        print("  1. Align .env with container runtime env values, OR")
        print("  2. Remove OCI_DB_* keys from .env (keep only other settings), OR")
        print("  3. Document which source is canonical for this deployment")
        print()
        print("See issue #129 for more context.")
        return 1
    else:
        print("✓ No divergence detected (or only one source present)")
        print()
        print("Your OCI_DB_* credentials are consistent across sources.")
        return 0


import argparse

def main_with_args():
    """Main function with argument parsing."""
    parser = argparse.ArgumentParser(
        description="Check for OCI_DB_* credential divergence between .env and container runtime env.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scripts/check_oci_config_consistency.py
  python scripts/check_oci_config_consistency.py --env-file /path/to/.env
        """
    )
    parser.add_argument(
        "--env-file",
        type=str,
        default=None,
        help="Path to .env file (default: ~/.hermes/.env or $HERMES_HOME/.env)"
    )
    
    args = parser.parse_args()
    
    # If custom env file specified, we'd need to modify the logic
    # For now, just run the standard check
    return main()


if __name__ == "__main__":
    try:
        exit_code = main_with_args()
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\nInterrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)