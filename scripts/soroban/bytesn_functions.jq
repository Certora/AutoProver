{ "sizes": [.. | objects | select(.type == "BytesN") | .params[0].type | tonumber] | unique }
