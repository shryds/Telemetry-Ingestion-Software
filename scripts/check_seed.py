# S = 7402
"""Derive the personalised parameters from S and print them."""
S = 7402
B = 180 + S % 121
D = 2 + S % 7
RECORDS = D * 3600 // 10
RAW_BUFFER = RECORDS * B

if __name__ == "__main__":
    print(f"S={S} B={B} bytes D={D} h records={RECORDS} raw_buffer={RAW_BUFFER} bytes")
