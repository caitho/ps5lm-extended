"""Authentication status only. No dumps of config, secrets, or gateway details."""
from .agents import check_chatgpt


def main():
    check_chatgpt()
    print("Codex reports ChatGPT sign-in. No model call made.")
    return 0
