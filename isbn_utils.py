"""ISBN validation and canonical edition identifier."""
import re


def normalize(value):
    return re.sub(r"[-\s\u200e\u200f]", "", str(value)).upper() if value is not None else ""


def isbn13(value):
    code = normalize(value)
    if re.fullmatch(r"[0-9]{9}[0-9X]", code):
        digits = [int(d) if d != "X" else 10 for d in code]
        if sum(weight * digit for weight, digit in zip(range(10, 0, -1), digits)) % 11:
            return None
        prefix = "978" + code[:9]
        return prefix + str(check_digit(prefix))
    if re.fullmatch(r"97[89][0-9]{10}", code) and check_digit(code[:12]) == int(code[-1]):
        return code
    return None


def check_digit(prefix):
    return -sum(int(digit) * (1 + 2 * (index % 2))
                for index, digit in enumerate(prefix)) % 10
