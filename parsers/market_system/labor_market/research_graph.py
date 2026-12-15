"""Inference for an exported, trained 01_text graph classifier."""

import gzip
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.special import expit, softmax

from .research_text import graph_text


class ResearchGraph:
    def __init__(self, path=None):
        from nltk.tokenize.punkt import PunktParameters, PunktSentenceTokenizer

        path = Path(path) if path is not None else Path(__file__).with_name('research_graph.json.gz')
        payload = gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_bytes()
        data = json.loads(payload)
        if data['format'] != 'research-graph-v1':
            raise ValueError('Неизвестный формат графовой модели')
        self.version = f"research-graph-{hashlib.sha256(payload).hexdigest()}"
        self.metadata = {'model_version':self.version,'research_sources':data['source_checksums']}
        self.words = {word:np.asarray(weights,dtype=float) for word,weights in data['words'].items()}
        self.edges = {word:{target:np.asarray(weights,dtype=float) for target,weights in edges.items()}
                      for word,edges in data['edges'].items()}
        self.intercepts = np.asarray(data['intercepts'],dtype=float)
        model = data['decision']
        self.classes = model['classes']
        self.vacancy = self.classes.index('vacancy')
        self.resume = self.classes.index('resume')
        self.coefficients = np.asarray(model['coefficients'],dtype=float)
        self.bias = np.asarray(model['intercepts'],dtype=float)
        self.announcement_threshold = model['announcement_threshold']
        self.ambiguity_margin = model['ambiguity_margin']
        self.min_confidence = model['min_confidence']
        params = PunktParameters()
        params.abbrev_types = set(data['punkt']['abbrevs'])
        params.collocations = {tuple(pair) for pair in data['punkt']['collocations']}
        params.sent_starters = set(data['punkt']['starters'])
        params.ortho_context.update(data['punkt']['orthography'])
        self.sentence_split = PunktSentenceTokenizer(params).tokenize
        self.stop_words = frozenset(data['stop_words'])

    def _active_features(self, sentences):
        words, edges = set(),set()
        for tokens in sentences:
            first = {}
            last = {}
            for index,token in enumerate(tokens):
                first.setdefault(token,index)
                last[token] = index
            words.update(self.words.keys() & first.keys())
            for source,position in first.items():
                targets = self.edges.get(source)
                if targets:
                    edges.update((source,target) for target in targets.keys() & last.keys()
                                 if position < last[target])
        return words,edges

    def classify(self, texts):
        for text in texts:
            sentences,entities = graph_text(text,self.sentence_split,self.stop_words)
            if not sentences:
                yield 'uncertain',None,None,entities
                continue
            words,edges = self._active_features(sentences)
            impact = self.intercepts.copy()
            for word in sorted(words):
                impact += self.words[word]
            for source,target in sorted(edges):
                impact += self.edges[source][target]
            signals = expit(impact)
            probabilities = softmax(self.coefficients@signals+self.bias)
            winner = probabilities.argmax()
            ambiguous = signals[0] >= self.announcement_threshold and abs(signals[1]-0.5) < self.ambiguity_margin
            label = 'uncertain' if ambiguous or probabilities[winner] < self.min_confidence else self.classes[winner]
            yield label,float(probabilities[self.vacancy]),float(probabilities[self.resume]),entities
