"""Load the existing trained bundle without training or changing its algorithm."""
import hashlib
import json
from market_system.labor_market import LaborMarketPipeline
from market_system.labor_market.research_graph import ResearchGraph
from market_system.paths import PROJECT_ROOT
from database.catalog import SPECIALTIES


class Inference:
    def __init__(self):
        models = PROJECT_ROOT/'parsers/models'
        skills = models/'dictionaries/skill_lexicon.json'
        occupations = models/'dictionaries/occupation_lexicon.json'
        classifier = ResearchGraph()
        self.pipeline = LaborMarketPipeline(classifier,skill_lexicon=skills,occupation_lexicon=occupations)
        self.metadata = classifier.metadata
        self.manifest = {'model':self.metadata,
                         'skill_lexicon_sha256':hashlib.sha256(skills.read_bytes()).hexdigest(),
                         'occupation_lexicon_sha256':hashlib.sha256(occupations.read_bytes()).hexdigest()}
        self.base_version = self.metadata['model_version']
        self.base_manifest = self.manifest.copy()
        self.pipeline.occupations.add_specialties(SPECIALTIES)
        # Hash the extraction inputs only. Changes to search hints or frequencies do not re-index posts.
        forms = {key:{name:item.get(name) for name in ('roles','forms','role_forms')} for key,item in SPECIALTIES.items()}
        payload = json.dumps(forms,ensure_ascii=False,sort_keys=True).encode('utf-8')
        catalog_hash = hashlib.sha256(b'occupation-catalog-v1\0'+occupations.read_bytes()+payload).hexdigest()
        self.pipeline.occupation_hash = catalog_hash
        self.pipeline.occupations.lexicon['version'] += '+catalog-v1'
        self.manifest = {**self.base_manifest,'occupation_lexicon_sha256':catalog_hash,'base':self.base_manifest}
        self.version = f'{self.base_version}+{catalog_hash}'

    def analyze(self, text):
        return self.pipeline.analyze(text)

    def permits_reclassification(self, previous_base):
        version = previous_base.get('model',{}).get('model_version','')
        return version == 'ensemble_20260924T064346Z_32b7a759' or version.startswith('research-graph-')

    def occupations_only(self, text, post_type):
        evidence = {'occupation_lexicon_sha256':self.pipeline.occupation_hash,
                    'occupation_lexicon_version':self.pipeline.occupations.lexicon['version']}
        if post_type:
            result = self.pipeline.occupations.extract(text,post_type)
            evidence.update({key:result[key] for key in ('occupation_ids','occupation_names','primary_occupation_id')})
            evidence.update(occupation_status=result['status'],occupation_mentions=result['mentions'],
                            occupation_extractor_version=result['extractor_version'])
        return evidence
