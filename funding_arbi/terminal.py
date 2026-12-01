"""Small Unicode-aware tables for terminal output."""
import shutil
import sys
import unicodedata


def display_width(text):
    return sum(0 if unicodedata.combining(c) else
               2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
               for c in str(text))


def print_table(headers, rows, right_align=()):
    rows = [[str(value) for value in row] for row in rows]
    widths = [max(display_width(row[i]) for row in [headers] + rows)
              for i in range(len(headers))]
    total_width = sum(widths) + 3 * (len(headers)-1)
    terminal_width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
    if terminal_width is not None and total_width > terminal_width:
        # Do not truncate symbols or let wide rows wrap into adjacent columns.
        for row in rows:
            for header, value in zip(headers, row):
                print(f'{header}: {value}')
            print()
        return

    def format_row(row):
        cells = []
        for i, value in enumerate(row):
            padding = ' ' * (widths[i] - display_width(value))
            cells.append(padding + value if i in right_align else value + padding)
        return ' | '.join(cells)

    print(format_row(headers))
    print('-+-'.join('-' * width for width in widths))
    for row in rows:
        print(format_row(row))
