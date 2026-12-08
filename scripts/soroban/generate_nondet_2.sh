#!/bin/bash

MY_DIR=$(dirname $(realpath $0))

BYTESN_HEADER=$2

TYPES_JSON=/tmp/types.json
IMPORTS_JSON=/tmp/imports.json
TYPES_FOR_FILE=/tmp/types_for_file.json
IMPORTS_FOR_FILE=/tmp/imports_for_file.json
ALL_TYPES_FOR_FILE=/tmp/all_types_for_file.json
ALL_FILES=/tmp/all_files.txt

cd $1

python $MY_DIR/parse_contracttypes.py . > $TYPES_JSON

python $MY_DIR/add_nondet_impls.py . > $IMPORTS_JSON

jq -r '.[]["file"]' $TYPES_JSON > $ALL_FILES
jq -r '.["needed"][]["impls"][]["used_in"][]["file"]' $IMPORTS_JSON >> $ALL_FILES

for f in $(sort $ALL_FILES | uniq); do
    echo processing $f
    
    jq "[ .[] | select(.[\"file\"] == \"$f\") ]" $TYPES_JSON > $TYPES_FOR_FILE

    python $MY_DIR/imported_nondet.py $TYPES_JSON $IMPORTS_JSON $f > $IMPORTS_FOR_FILE

    jq -s 'add' $TYPES_FOR_FILE $IMPORTS_FOR_FILE > $ALL_TYPES_FOR_FILE

    if ! fgrep -q "use cvlr::nondet::Nondet;" $f; then
	cat >> $f <<EOF
use cvlr::nondet::Nondet;
use cvlr_soroban_derive::rule;
use cvlr_soroban::*;
EOF
    fi

    if [[ "$f" != *"sanity.rs" ]]; then
	jq -rf $MY_DIR/bytesn_functions.jq < $ALL_TYPES_FOR_FILE | jinja2 $MY_DIR/bytesn_functions.j2 >> $f
    fi
    
    (jq -f $MY_DIR/nonrec.jq < $ALL_TYPES_FOR_FILE |  jq '{ "types": [ .[] | select(has("fields") and (.["fields"][0] | has("name")))]}' | jinja2 $MY_DIR/struct_nondet.j2) >> $f
	
    (jq -f $MY_DIR/nonrec.jq < $ALL_TYPES_FOR_FILE |  jq '{ "types": [ .[] | select(has("fields") and (.["fields"][0] | has("name") | not))]}' | jinja2 $MY_DIR/struct_unnamed_nondet.j2) >> $f
	
    (jq -f $MY_DIR/nonrec.jq < $ALL_TYPES_FOR_FILE | jq  '{ "types": [ .[] | select(has("variants")) ]}' | jinja2 $MY_DIR/enum_nondet.j2) >> $f

done
