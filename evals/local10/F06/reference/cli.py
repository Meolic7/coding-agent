def main(argv, stdout, stderr):
    if len(argv) != 1:
        print("usage: greet NAME", file=stderr)
        return 2
    print("Hello " + argv[0], file=stdout)
    return 0
