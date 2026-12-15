"""Export the trained 01_text checkpoints in an inference-only format.

Run on trusted checkpoints in the research Python environment. The export only
contains graph features used by the final experts, weights and preprocessing data.
"""

import argparse
import csv
import hashlib
import json
from pathlib import Path

import cloudpickle


QUESTIONS = ('announcement_other','vacancy_resume')


def load(path):
    with path.open('rb') as stream:
        return cloudpickle.load(stream)


def export(source, nlp, output):
    files = {name:source/name for name in (
        'binary_models.pkl','meta_model.pkl','word_graph_nodes.csv','word_graph_edges.csv')}
    binary = load(files['binary_models.pkl'])['experts']
    meta = load(files['meta_model.pkl'])
    with files['word_graph_nodes.csv'].open(encoding='utf-8-sig',newline='') as stream:
        nodes = [row['word'] for row in csv.DictReader(stream)]
    with files['word_graph_edges.csv'].open(encoding='utf-8-sig',newline='') as stream:
        edges = [(row['source'],row['target']) for row in csv.DictReader(stream)]

    weights = {}
    intercepts = []
    for column,question in enumerate(QUESTIONS):
        expert = binary[question].named_steps
        indices = expert['columns'].columns_
        model = expert['model']
        if model.classes_.tolist() != [0,1] or max(indices) >= len(nodes)+len(edges):
            raise ValueError(f'Чекпойнт {question} не соответствует графу')
        for index,value in zip(indices,model.coef_[0],strict=True):
            weights.setdefault(int(index),[0.0,0.0])[column] = float(value)
        intercepts.append(float(model.intercept_[0]))

    word_weights = {}
    edge_weights = {}
    for index,coefs in sorted(weights.items()):
        if index < len(nodes):
            word_weights[nodes[index]] = coefs
        else:
            first,last = edges[index-len(nodes)]
            edge_weights.setdefault(first,{})[last] = coefs

    decision = meta['meta']
    data = {
        'format':'research-graph-v1',
        'source_checksums':{name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in files.items()},
        'words':word_weights,'edges':edge_weights,'intercepts':intercepts,
        'stop_words':sorted(set((nlp/'english').read_text(encoding='utf-8').lower().splitlines()+
                                (nlp/'russian').read_text(encoding='utf-8').lower().replace('ё','е').splitlines())
                            - {'не','ни','нет','без','not','no','nor','without'}),
        'punkt': {
            'abbrevs':(nlp/'abbrev_types.txt').read_text(encoding='utf-8').splitlines(),
            'collocations':[line.split('\t') for line in (nlp/'collocations.tab').read_text(encoding='utf-8').splitlines()],
            'starters':(nlp/'sent_starters.txt').read_text(encoding='utf-8').splitlines(),
            'orthography':{key:int(value) for key,value in
                           (line.split('\t') for line in (nlp/'ortho_context.tab').read_text(encoding='utf-8').splitlines())},
        },
        'decision': {
            'classes':decision.classes_.tolist(),'coefficients':decision.coef_.tolist(),
            'intercepts':decision.intercept_.tolist(),
            **{name:float(meta['selected'][name]) for name in
               ('announcement_threshold','ambiguity_margin','min_confidence')},
        },
    }
    output.write_text(json.dumps(data,ensure_ascii=False,separators=(',',':'),allow_nan=False),encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path,help='Directory with both checkpoints and the two graph CSV files')
    parser.add_argument('nlp',type=Path,help='Directory with Russian Punkt tables and both stop-word lists')
    parser.add_argument('output',type=Path,help='Path to the inference bundle JSON')
    args = parser.parse_args()
    export(args.source,args.nlp,args.output)
